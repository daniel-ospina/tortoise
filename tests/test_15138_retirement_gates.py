#!/usr/bin/env python3
"""The #15138 retirement ORDER, enforced — the refusals are the safety property.

`docs/ops/graph-retirement-plan-15138.md` states the order in prose:
``freeze → dump → declare → re-home → tombstone → verify → purge``.

Prose cannot refuse. These tests pin the four gates that must hold, because each
one has a measured failure behind it:

1. **`live-v4` cannot be tombstoned** — the 2026-12-11 owner Decision Relay
   lifted the 2026-11-07 `#11469` hold and `live-v4` was promoted to `default`;
   the product refuses to tombstone a default row, so the tool refuses it as
   not a retirement candidate and the tombstone predicate still rejects
   `kind='default'`. No reopen flag exists.
2. **No tombstone without a verified dump** — `#15170`: the record is written but
   store-wide lossy with per-graph coverage UNMEASURED, so the dump is the only
   verified faithful copy.
3. **The empty graph is the rehearsal** — `acl-verify` must reach
   ``tombstone_verified`` before anything holding data is tombstoned.
4. **No purge before the dump is copied out of the product's pool** — the purge
   deletes ``backups/{ORG}/{GID}/…`` for every tombstone it purges, i.e. the only
   verified copy (plan §4 Step 5).

Plus: the tombstone predicate is checked against the ROW as observed, so a
default row (which the product refuses to tombstone) cannot be recorded as a
verified tombstone.

Pure logic — no network, no database, no graph.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import retire_graphs_15138 as rg


@pytest.fixture(autouse=True)
def ledger_dir(tmp_path, monkeypatch):
    """Never write into docs/evidence from a test."""
    monkeypatch.setattr(rg, "LEDGER_DIR", tmp_path / "ledger")
    return tmp_path / "ledger"


def _seed(graph: str, *stages: str, **evidence) -> None:
    led = rg.read_ledger(graph)
    led.setdefault("stages", {})
    for s in stages:
        led["stages"][s] = {"evidence": evidence.get(s, "seeded")}
    rg.write_ledger(graph, led)


def _run_all_until(graph: str, last: str, **ev) -> None:
    for s in rg.STAGES:
        _seed(graph, s, **ev)
        if s == last:
            return


# ── 1. live-v4 is excluded by default topology (hold lifted) ──────────

def test_live_v4_tombstone_is_refused_as_default_topology():
    """The 2026-12-11 Decision Relay lifted the #11469 hold and promoted
    `live-v4` to `default`; the product refuses a default row, so it is not a
    retirement candidate — even with every order precondition recorded."""
    _run_all_until("live-v4", "dumped_verified",
                   **{"dumped_verified": {"copied_out_to": "/archive/live4.dump"}})
    ok, why = rg.gate("live-v4", "tombstoned", rg.read_ledger("live-v4"))
    assert ok is False
    assert "not a retirement candidate" in why
    assert "default" in why
    assert "HELD" not in why


def test_live_v4_purge_is_refused_too():
    """The same default-row exclusion covers the irreversible purge stage."""
    _run_all_until("live-v4", "tombstone_verified")
    ok, why = rg.gate("live-v4", "purged", rg.read_ledger("live-v4"))
    assert ok is False
    assert "not a retirement candidate" in why
    assert "HELD" not in why


def test_live_v4_has_no_hold_and_no_reopen_flag(capsys):
    """The superseded hard `--reopen-11469` block is gone, not merely bypassed."""
    import inspect

    assert "hold" not in rg.GRAPHS["live-v4"]
    assert "reopen_11469" not in inspect.signature(rg.gate).parameters
    with pytest.raises(SystemExit) as excinfo:
        rg.main(["tombstone", "--graph", "live-v4", "--execute",
                 "--reopen-11469", "https://github.com/x/y/issues/11469#c1"])
    assert excinfo.value.code == 2
    assert "--reopen-11469" in capsys.readouterr().err


def test_live_v4_freeze_and_dump_are_allowed():
    """The default-row exclusion blocks tombstone/purge — NOT the freeze or
    the insurance copy."""
    led = rg.read_ledger("live-v4")
    ok, _ = rg.gate("live-v4", "dumped", led)
    assert ok is True
    _seed("live-v4", "dumped")
    ok, _ = rg.gate("live-v4", "frozen", rg.read_ledger("live-v4"))
    assert ok is True


def test_canonical_is_never_retirable():
    ok, why = rg.gate("canonical", "tombstoned", rg.read_ledger("canonical"))
    assert ok is False
    assert "not a retirement candidate" in why


# ── 2. no tombstone without a verified dump ────────────────────────────

def test_tombstone_without_a_verified_dump_is_refused():
    ok, why = rg.gate("acl-verify", "tombstoned", rg.read_ledger("acl-verify"))
    assert ok is False
    assert "dumped_verified" in why


def test_tombstone_after_dumped_but_not_verified_is_still_refused():
    """A pre-freeze INSURANCE copy is not the artifact the gate trusts."""
    _seed("acl-verify", "dumped", "frozen", "declared", "rehomed")
    ok, why = rg.gate("acl-verify", "tombstoned", rg.read_ledger("acl-verify"))
    assert ok is False
    assert "dumped_verified" in why


def test_full_order_makes_the_tombstone_ready():
    _seed("acl-verify", "dumped", "frozen", "declared", "rehomed",
          "dumped_verified")
    ok, why = rg.gate("acl-verify", "tombstoned", rg.read_ledger("acl-verify"))
    assert ok is True, why


def test_an_out_of_order_stage_is_refused_with_the_missing_one_named():
    ok, why = rg.gate("live-v5", "rehomed", rg.read_ledger("live-v5"))
    assert ok is False
    assert "declared" in why


# ── 3. the rehearsal is the order ──────────────────────────────────────

def test_live_v5_cannot_be_tombstoned_before_the_rehearsal_completes():
    _seed("live-v5", "dumped", "frozen", "declared", "rehomed",
          "dumped_verified")
    ok, why = rg.gate("live-v5", "tombstoned", rg.read_ledger("live-v5"))
    assert ok is False
    assert "rehearsal" in why and "acl-verify" in why


def test_after_the_rehearsal_live_v5_may_proceed():
    _run_all_until("acl-verify", "tombstone_verified", **{
        "tombstone_verified": {"dumped_copy_path": "/backups/live-4.dump"},
    })
    _seed("live-v5", "dumped", "frozen", "declared", "rehomed",
          "dumped_verified")
    ok, why = rg.gate("live-v5", "tombstoned", rg.read_ledger("live-v5"))
    assert ok is True, why


def test_acl_verify_itself_needs_no_rehearsal():
    _seed("acl-verify", "dumped", "frozen", "declared", "rehomed",
          "dumped_verified")
    ok, why = rg.gate("acl-verify", "tombstoned", rg.read_ledger("acl-verify"))
    assert ok is True, why


# ── 4. the tombstone predicate, checked against the ROW ────────────────

def test_verified_tombstone_requires_the_row_to_be_observed():
    _seed("acl-verify", *rg.STAGES[:6])
    ok, why = rg.gate("acl-verify", "tombstoned", rg.read_ledger("acl-verify"))
    assert ok is True
    ok, why = rg.gate("acl-verify", "tombstone_verified",
                      rg.read_ledger("acl-verify"))
    assert ok is False
    assert "row_observed" in why


@pytest.mark.parametrize("row,needle", [
    ({"kind": "default", "status": "deleted", "deleted_at": "t", "purged_at": None},
     "kind"),
    ({"kind": "custom", "status": "active", "deleted_at": None, "purged_at": None},
     "status"),
    ({"kind": "custom", "status": "deleted", "deleted_at": None, "purged_at": None},
     "deleted_at"),
    ({"kind": "custom", "status": "deleted", "deleted_at": "t",
      "purged_at": "2026-12-01"}, "purged_at"),
])
def test_the_predicate_rejects_each_failure_shape(row, needle, ledger_dir):
    led = rg.read_ledger("acl-verify")
    led.setdefault("stages", {})
    for s in rg.STAGES[:5]:
        led["stages"][s] = {"evidence": "seeded"}
    led["stages"]["tombstoned"] = {"row_observed": row}
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "tombstone_verified",
                      rg.read_ledger("acl-verify"))
    assert ok is False
    assert needle in why


def test_the_predicate_accepts_an_unpurged_custom_tombstone():
    led = rg.read_ledger("acl-verify")
    led.setdefault("stages", {})
    for s in rg.STAGES[:5]:
        led["stages"][s] = {"evidence": "seeded"}
    led["stages"]["tombstoned"] = {"row_observed": {
        "id": "g_d99392a8c0334f37be7efd8219", "kind": "custom",
        "status": "deleted", "deleted_at": "2026-12-04T16:00:00Z",
        "purged_at": None,
    }}
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "tombstone_verified",
                      rg.read_ledger("acl-verify"))
    assert ok is True, why


# ── 5. purge does not erase the only verified copy ─────────────────────

OLD_TS = "2026-01-01T00:00:00Z"        # far outside the 7-day window
PURGED_TS = "2026-01-09T00:00:00Z"     # 8 days later: the window has elapsed


def _purged_row(*, purged_at: str = PURGED_TS, graph: str = "acl-verify",
                **over) -> dict:
    """A `graph_metadata` row as it looks AFTER a real purge."""
    row = {"id": rg.GRAPHS[graph]["graph_id"],
           "org_id": rg.TENANT,
           "kind": "custom", "status": "deleted", "deleted_at": OLD_TS,
           "purged_at": purged_at, "purged_residual": False}
    row |= over
    return row
FRESH_TS = "2026-12-04T15:00:00Z"      # inside it (as of the lane's clock)


def _seed_tombstone(graph: str, *, deleted_at: str, copy_out: bool = False,
                    purged_row: dict | None = None) -> None:
    led = rg.read_ledger(graph)
    led.setdefault("stages", {})
    for st in ("dumped", "frozen", "declared", "rehomed"):
        led["stages"][st] = {"evidence": "seeded"}
    led["stages"]["dumped_verified"] = (
        {"evidence": "seeded", "copied_out_to": "/archive/x.dump"}
        if copy_out else {"evidence": "seeded"})
    led["stages"]["tombstoned"] = {"row_observed": {
        "kind": "custom", "status": "deleted", "deleted_at": deleted_at,
        "purged_at": None}}
    led["stages"]["tombstone_verified"] = {"evidence": "confirmed"}
    if purged_row is not None:
        led["stages"]["purged"] = {"row_observed": purged_row}
    rg.write_ledger(graph, led)


def test_purge_refuses_without_the_store_wide_acknowledgement():
    """The endpoint takes no graph/org and erases EVERY expired tombstone."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"))
    assert ok is False
    assert "STORE-WIDE" in why
    assert "--acknowledge-store-wide-purge" in why


def test_purge_is_refused_until_the_dump_is_copied_out():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=False)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True)
    assert ok is False
    assert "COPIED OUT" in why


def test_purge_refuses_inside_the_restore_window():
    """The product SKIPS a tombstone younger than the grace period, so a 2xx
    would attest a purge that erased nothing."""
    _seed_tombstone("acl-verify", deleted_at=FRESH_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    assert "erases NOTHING" in why


def test_purge_refuses_when_another_ordered_graph_has_no_copy_out():
    """A store-wide purge erases the dumps of EVERY tombstone it purges, so one
    graph's copy-out does not protect the others."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    _seed_tombstone("live-v5", deleted_at=OLD_TS, copy_out=False)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    assert "live-v5" in why


def test_purge_proceeds_once_the_copy_is_recorded_and_the_window_elapsed():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is True, why


def test_recording_purged_requires_an_observed_row():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is True
    # ...but the RECORD is not complete without purged_at.
    led = rg.read_ledger("acl-verify")
    led["stages"]["purged"] = {"evidence": "it returned 200"}
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      now=1796400000.0)
    assert ok is False
    assert "purged needs the ROW" in why
    # And the message must name EVERY field the predicate reads — an operator
    # told two of seven concludes the observation was partial when it was the
    # message that was (review cycle 4, P2-4).
    for field in rg._PURGED_ROW_SHAPE:
        assert field in why, field


def test_recording_purged_accepts_a_stamped_row():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True,
                    purged_row=_purged_row())
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      now=1796400000.0)
    assert ok is True, why


def test_a_residual_row_is_not_a_purged_graph():
    """`purged_residual` means the ownership guard KEPT the namespace."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True,
                    purged_row=_purged_row(purged_residual=True))
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      now=1796400000.0)
    assert ok is False
    assert "purged_residual" in why


# ── the CLI: refusals exit 2, the dry run never sends ──────────────────

def test_cli_refuses_live_v4_tombstone_with_exit_2(capsys):
    rc = rg.main(["tombstone", "--graph", "live-v4", "--execute"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "not a retirement candidate" in err
    assert "default" in err


def test_cli_dry_run_prints_the_request_and_does_not_record(capsys):
    _seed("acl-verify", *rg.STAGES[:5])
    rc = rg.main(["tombstone", "--graph", "acl-verify"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DELETE" in out and "/v1/graphs/g_d99392a8c0334f37be7efd8219" in out
    assert "dry run" in out
    # The ledger did NOT gain a tombstoned record from a dry run.
    assert "tombstoned" not in rg.read_ledger("acl-verify")["stages"]


def test_cli_record_refuses_a_stage_whose_precondition_is_missing(capsys):
    rc = rg.main(["record", "--graph", "live-v5", "--stage", "purged",
                  "--evidence", "pretend"])
    assert rc == 2
    assert "requires" in capsys.readouterr().err


def test_cli_record_writes_the_evidence_verbatim(capsys):
    _seed("acl-verify", "dumped")
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "frozen",
                  "--evidence", "total=0 twice, 5m apart"])
    assert rc == 0
    led = rg.read_ledger("acl-verify")
    assert led["stages"]["frozen"]["evidence"] == "total=0 twice, 5m apart"


def test_the_plan_rendering_names_the_graphs_and_state(capsys):
    rc = rg.main(["plan"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "acl-verify" in out and "live-v4" in out
    assert "not a retirement candidate" in out
    assert "HOLD" not in out
    assert "canonical" in out


def test_ledger_files_are_one_per_graph(tmp_path):
    _seed("acl-verify", "dumped")
    _seed("live-v5", "dumped")
    names = sorted(p.name for p in rg.LEDGER_DIR.glob("*.json"))
    assert names == ["acl-verify.json", "live-v5.json"]
    # Per-graph verification is #15138's acceptance line: a single shared file
    # could not state it.
    assert json.loads((rg.LEDGER_DIR / "live-v5.json").read_text())["graph"]


def test_the_tombstone_predicate_is_documented_as_a_superset():
    """The plan says the purge re-checks a SUBSET (no `kind`). Pin that the
    tool's predicate is the operator's, stricter one — so nobody "fixes" it
    down to what `_row_still_tombstoned` reads."""
    assert rg.TOMBSTONE_PREDICATE["kind"] == "custom"
    assert rg.TOMBSTONE_PREDICATE["purged_at"] is None


# ── the declaration is not allowed to drift from the order ─────────────

def test_every_stage_has_a_precondition_entry():
    """A stage with no PRECONDITIONS row would KeyError inside `gate` — or, worse,
    a typo'd key would make a precondition silently absent from the check."""
    assert set(rg.PRECONDITIONS) == set(rg.STAGES)


def test_no_graph_carries_the_superseded_hold():
    """The 2026-12-11 Decision Relay superseded the 2026-11-07 #11469 hold;
    keeping a dead hold block would be an inert gate."""
    for graph, spec in rg.GRAPHS.items():
        assert "hold" not in spec, graph


def test_every_graph_names_a_namespace_and_a_fate():
    for graph, spec in rg.GRAPHS.items():
        assert spec["namespace"], graph
        assert spec["fate"], graph
        assert isinstance(spec["retirable"], bool), graph


def test_acl_verify_is_the_first_graph_in_the_plan_rendering(capsys):
    """The rehearsal must be the first thing the operator reads."""
    rg.main(["plan"])
    out = capsys.readouterr().out
    assert out.index("acl-verify") < out.index("live-v5")
    assert out.index("live-v5") < out.index("canonical")


def test_team_waits_for_live_v5():
    """The brief's order is acl-verify → live-v5 → team; each inherits the
    previous graph's proof rather than re-earning it on data."""
    _run_all_until("acl-verify", "tombstone_verified",
                   **{"tombstone_verified": {"dumped_copy_path": "/a.dump"}})
    _seed("team", "dumped", "frozen", "declared", "rehomed", "dumped_verified")
    ok, why = rg.gate("team", "tombstoned", rg.read_ledger("team"))
    assert ok is False
    assert "live-v5" in why

    _run_all_until("live-v5", "tombstone_verified",
                   **{"tombstone_verified": {"dumped_copy_path": "/b.dump"}})
    ok, why = rg.gate("team", "tombstoned", rg.read_ledger("team"))
    assert ok is True, why


def test_the_retirement_order_excludes_the_promoted_default_graph():
    assert "live-v4" not in rg.RETIREMENT_ORDER
    assert rg.RETIREMENT_ORDER[0] == "acl-verify"
    assert all(g in rg.GRAPHS for g in rg.RETIREMENT_ORDER)
    assert rg.GRAPHS["live-v4"]["retirable"] is False
    assert "default" in rg.GRAPHS["live-v4"]["row"]


# ── the review cycle's findings, pinned ────────────────────────────────

def test_execute_is_refused_on_a_record_only_verb(capsys):
    """`--execute` used to be accepted and silently ignored, so a script read
    exit 0 as "the stage was issued"."""
    _seed("acl-verify", "dumped")
    rc = rg.main(["freeze", "--graph", "acl-verify", "--execute"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "issues no request" in err


def test_a_transport_failure_is_not_read_as_success(monkeypatch, capsys):
    """A dropped connection may still have landed the request — the tool must
    say so instead of raising a traceback that invites a blind retry."""
    import urllib.error
    _seed("acl-verify", *rg.STAGES[:5])

    def _boom(*a, **k):
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(rg.urllib.request, "urlopen", _boom)
    rc = rg.main(["tombstone", "--graph", "acl-verify", "--execute",
                  "--key", "x"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "OBSERVE the row before re-issuing" in out
    assert "tombstoned" not in rg.read_ledger("acl-verify")["stages"]


def test_already_running_is_flagged_not_reported_as_a_purge(monkeypatch, capsys):
    class _Resp:
        status = 200

        def read(self):
            return b'{"status": "already_running"}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    monkeypatch.setattr(rg.urllib.request, "urlopen", lambda *a, **k: _Resp())
    rc = rg.main(["purge", "--graph", "acl-verify", "--execute", "--key", "x",
                  "--acknowledge-store-wide-purge"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "already_running" in captured.err
    assert "did nothing" in captured.err


def test_purged_can_actually_be_recorded(capsys):
    """MEASURED P1: `record --stage purged` could NEVER succeed — the store-wide
    acknowledgement was not threaded to `record`, and `recording=True` read the
    row out of the very ledger entry the command was about to write. The only
    route to a recorded purge was hand-editing the ledger, which bypasses every
    gate in this tool."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                  "--evidence", "observed in graph_metadata",
                  "--row", json.dumps(_purged_row())])
    assert rc == 0
    assert "purged" in rg.read_ledger("acl-verify")["stages"]


def test_recording_purged_without_a_row_is_refused():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                  "--evidence", "it returned 200"])
    assert rc == 2


def test_a_stale_tombstone_row_is_never_carried_forward(capsys):
    """MEASURED P2 (cycle 5): `tombstoned` OWNS the row every later gate reads,
    so carrying it forward is the fail-OPEN version of the copy-out bug — after
    a resurrection-and-re-tombstone (the 2026-12-03 incident) the
    `tombstone_verified` predicate would pass on a row read BEFORE the namespace
    came back, and the purge's restore window would measure from that stamp."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    before = rg.read_ledger("acl-verify")["stages"]["tombstoned"]["row_observed"]
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "tombstoned",
                  "--evidence", "re-tombstoned after it came back"])
    assert rc == 2
    assert "would keep it" in capsys.readouterr().err
    assert rg.read_ledger("acl-verify")["stages"]["tombstoned"][
        "row_observed"] == before          # untouched, not silently kept
    # the honest re-record: the row as it reads NOW
    fresh = dict(before, deleted_at="2026-05-05T00:00:00Z")
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "tombstoned",
                  "--evidence", "re-tombstoned after it came back",
                  "--row", json.dumps(fresh)])
    assert rc == 0
    assert rg.read_ledger("acl-verify")["stages"]["tombstoned"][
        "row_observed"]["deleted_at"] == "2026-05-05T00:00:00Z"


def test_a_copy_out_on_the_wrong_stage_is_refused(capsys):
    """A copy-out recorded where no gate reads it reports success and leaves the
    precondition unmet — the state that invites the hand-edit bypass."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "copied it",
                  "--copied-out-to", "/archive/v.dump"])
    assert rc == 2
    assert "read only on --stage dumped_verified" in capsys.readouterr().err
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "copied it",
                  "--dumped-copy-path", "/archive/v.dump"])
    assert rc == 2
    assert "read only on --stage tombstone_verified" in capsys.readouterr().err
    # ...and on the stage that owns it, it works — when it does not contradict
    # the OTHER copy field, which the projected-ledger check refuses.
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "copied it",
                  "--dumped-copy-path", "/archive/x.dump"])
    assert rc == 0
    # a DIFFERENT path on the other stage is the ambiguity the gate refuses at
    # RECORD time now, not only at purge time
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "copied it again",
                  "--dumped-copy-path", "/archive/v.dump"])
    assert rc == 2


def test_the_vet_guidance_names_the_stage_that_owns_the_row():
    """Two operator-facing instructions in one tool disagreed about which stage
    owns the row — following the `vet` one was deterministically refused."""
    text = rg._guidance("acl-verify", "tombstone_verified")
    assert "--stage tombstoned --row" in text
    assert "--stage tombstone_verified --row" not in text


def test_an_unreadable_deleted_at_does_not_skip_the_restore_window():
    """MEASURED P2: `_parse_ts` returning None was treated exactly like an
    ABSENT stamp, so an unparseable one silently disabled the window check and
    a purge inside the 7 days ran (erasing nothing) with a 2xx."""
    _seed_tombstone("acl-verify", deleted_at="last week", copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    # the refusal now names the row as the problem, one step earlier and with
    # the same conclusion: the window cannot be computed, so the purge is not
    # armed (cycle-7 P1: it used to be SKIPPED when the row was cleared)
    assert "restore window" in why or "not a readable timestamp" in why


def test_a_tombstone_row_with_an_unreadable_stamp_is_not_verified():
    """The same value must be refused one stage earlier, where it is recorded."""
    _seed_tombstone("acl-verify", deleted_at="last week", copy_out=True)
    ok, why = rg.gate("acl-verify", "tombstone_verified",
                      rg.read_ledger("acl-verify"))
    assert ok is False
    assert "not a readable timestamp" in why


def test_a_purged_row_must_be_a_purged_TOMBSTONE(capsys):
    """MEASURED P2: `if not row.get("purged_at")` was the whole check, so any
    non-empty string attested the ONE irreversible step. `yes`, an ACTIVE row,
    and another graph's row all passed and then rendered `✓ purged recorded`
    with nothing left to do."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    lie = {"purged_at": "yes", "status": "active", "kind": "default"}
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "trust me", "--row", json.dumps(lie)]) == 2
    # a purged row observed for a DIFFERENT graph is the same false PASS
    other = dict(_purged_row(), id="g_someone_elses_graph")
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "x", "--row", json.dumps(other)]) == 2
    # ...as is one stamped in the FUTURE
    early = _purged_row(purged_at="2099-01-03T00:00:00Z")
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "x", "--row", json.dumps(early)]) == 2
    assert "purged" not in rg.read_ledger("acl-verify")["stages"]


def test_a_string_residual_is_not_the_absence_of_residue():
    """`purged_residual: "true"` is truthy but `is True` is False — the check
    must not depend on the JSON type the observer happened to send."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      row=_purged_row(purged_residual="true"))
    assert ok is False
    assert "purged_residual" in why


def test_an_evidence_only_rerecord_neither_drops_nor_invents_a_copy_out(capsys):
    """MEASURED P2 (cycle 3): re-recording `dumped_verified` to update its
    evidence dropped `copied_out_to`, after which the purge refused "no
    copy-out" over a copy that exists — and the obvious remedy is hand-editing
    the ledger, the bypass this tool exists to prevent.

    Silent carry-forward would be worse in the other direction (the fail-OPEN
    version): a re-record after a RE-TAKEN dump would keep the path of the copy
    of the OLD one, and the purge would read that as evidence the current dump
    is safe outside the pool. So it refuses and asks."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "re-read the manifest"])
    assert rc == 2
    assert "already records a copied_out_to" in capsys.readouterr().err
    # the ledger is untouched
    assert rg.read_ledger("acl-verify")["stages"]["dumped_verified"][
        "copied_out_to"] == "/archive/x.dump"
    # re-supplying it (confirming the copy is still the verified dump's) works
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "re-read the manifest",
                  "--copied-out-to", "/archive/x.dump"])
    assert rc == 0
    # ...and so does explicitly clearing it
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "dump must be re-taken",
                  "--copied-out-to", ""])
    assert rc == 0
    assert "copied_out_to" not in rg.read_ledger("acl-verify")["stages"][
        "dumped_verified"]


def test_a_short_grace_purge_is_still_recordable():
    """⛔ The predicate must NOT require the full 7-day gap: the endpoint takes
    an operator `grace_days` override below the standard window (with
    `confirm_short_grace`), so a REAL purge can sit inside it. Requiring the gap
    would make a genuine purge unrecordable."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    row = _purged_row(purged_at="2026-01-02T00:00:00Z")  # 1 day, short grace
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True, row=row)
    assert ok is True, why


# ── the purge predicate, clause by clause (cycle-4 P2-3) ───────────────
# Deleting `kind`/`status` from `_purge_predicate_failures` left the suite green,
# so an ACTIVE (restored) row could be recorded as purged again. Each clause gets
# its own case, and each case fails if ONLY that clause is removed.

@pytest.mark.parametrize("over,needle", [
    ({"kind": "default"}, "kind="),
    ({"status": "active"}, "status="),
    ({"deleted_at": None}, "deleted_at is empty"),
    ({"deleted_at": "last week"}, "deleted_at="),
    ({"purged_at": None}, "purged_at is empty"),
    ({"purged_at": "yes"}, "purged_at="),
    ({"purged_at": "2099-01-01T00:00:00Z"}, "future"),
    ({"id": "g_someone_else"}, "id="),
    ({"org_id": "9999"}, "org_id="),
    ({"purged_residual": True}, "purged_residual="),
    ({"purged_residual": "true"}, "purged_residual="),
])
def test_every_purge_predicate_clause_fires_alone(over, needle):
    bad = rg._purge_predicate_failures(_purged_row(**over), "acl-verify",
                                       {}, now=1796400000.0)
    assert bad, f"no refusal for {over}"
    assert any(needle in b for b in bad), (over, bad)


def test_the_purge_predicate_accepts_a_clean_row():
    assert rg._purge_predicate_failures(_purged_row(), "acl-verify", {},
                                        now=1796400000.0) == []


def test_the_recorded_tombstone_id_must_match_the_purged_row():
    """A row that is a purged tombstone of a DIFFERENT incarnation of the same
    namespace is still not this graph's purge."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    led = rg.read_ledger("acl-verify")
    led["stages"]["tombstoned"]["row_observed"]["id"] = "g_the_old_one"
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      row=_purged_row(), now=1796400000.0)
    assert ok is False
    assert "different graph's row" in why


def test_team_may_record_the_residual_purge_the_plan_predicts():
    """⛔ `team_{org}`'s namespace does not derive from a gid, so the purge's
    ownership guard RETAINS it — the plan (§5.4) and this row's own `fate`
    predict that. Refusing every residual made the stage that erased the bytes
    unrecordable for the one graph the plan expects to leave residue."""
    assert rg.GRAPHS["team"]["expect_residual"] is True
    _seed_tombstone("team", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("team", "purged", rg.read_ledger("team"),
                      acknowledge_store_wide=True, recording=True,
                      row=_purged_row(graph="team", purged_residual=True),
                      now=1796400000.0)
    assert ok is True, why


def test_no_other_graph_may_claim_a_residual_purge():
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, recording=True,
                      row=_purged_row(purged_residual=True),
                      now=1796400000.0)
    assert ok is False
    assert "operator question" in why


def test_two_different_copy_outs_are_ambiguity_not_evidence():
    """The gate accepts either field, so both being set to DIFFERENT paths means
    one is stale — and which one is not a gate's guess to make."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    led = rg.read_ledger("acl-verify")
    led["stages"]["tombstone_verified"]["dumped_copy_path"] = "/archive/NEW.dump"
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    assert "one of" in why and "stale" in why


def test_the_printed_row_shape_is_the_one_the_predicate_reads():
    """A refusal that names two of seven fields makes the operator believe the
    observation was partial when it was the message."""
    import inspect
    src = inspect.getsource(rg._purge_predicate_failures)
    for field in rg._PURGED_ROW_SHAPE:
        assert f'"{field}"' in src, field


# ── cycle-6 findings, pinned ───────────────────────────────────────────

def test_the_clear_form_the_refusal_prints_actually_works(capsys):
    """MEASURED P2: the refusal said `--row '' to clear it`, and `--row ''` was
    itself refused (falsy → "no row given" → the same refusal) — so the only
    route off a stale row was hand-editing the ledger."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "tombstoned",
                  "--evidence", "the namespace came back", "--row", ""])
    assert rc == 0
    assert "row_observed" not in rg.read_ledger("acl-verify")["stages"][
        "tombstoned"]
    # ...and with the row gone, `tombstone_verified` refuses instead of
    # validating a row that is no longer recorded
    ok, why = rg.gate("acl-verify", "tombstone_verified",
                      rg.read_ledger("acl-verify"))
    assert ok is False and "needs the ROW" in why


def test_a_first_record_without_a_row_does_not_claim_one_exists(capsys):
    """MEASURED P2: the refusal fired on a stage with NO row, telling the
    operator it 'already records a row_observed' over an empty ledger."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rg.write_ledger("live-v5", {"graph": "live-v5", "stages": {
        "dumped": {}, "frozen": {}, "declared": {}, "rehomed": {},
        "dumped_verified": {"copied_out_to": "/b.dump"}}})
    rc = rg.main(["record", "--graph", "live-v5", "--stage", "tombstoned",
                  "--evidence", "deleted it, row not read yet"])
    assert rc == 0                     # nothing to carry forward
    assert "row_observed" not in rg.read_ledger("live-v5")["stages"][
        "tombstoned"]
    assert "already records" not in capsys.readouterr().err


def test_a_second_purge_must_re_observe(capsys):
    """MEASURED P2: `purged` OWNS its row too. Carrying the first purge's
    `purged_at` forward under the SECOND purge's evidence attests the first
    event as if it were the second."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "first", "--row",
                    json.dumps(_purged_row())]) == 0
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                  "--evidence", "SECOND purge after the namespace returned"])
    assert rc == 2
    assert "already records a row_observed" in capsys.readouterr().err
    # the honest re-record
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                  "--evidence", "SECOND purge after the namespace returned",
                  "--row", json.dumps(_purged_row(purged_at="2026-02-01T00:00:00Z"))])
    assert rc == 0
    assert rg.read_ledger("acl-verify")["stages"]["purged"][
        "row_observed"]["purged_at"] == "2026-02-01T00:00:00Z"


def test_a_record_that_would_create_the_ambiguity_is_refused(capsys):
    """MEASURED P2: the write that CREATED the two-different-copies state
    exited 0 with "recorded", and every later gate then refused."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)  # /archive/x.dump
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "the new copy",
                  "--dumped-copy-path", "/archive/NEW.dump"])
    assert rc == 2
    assert "two DIFFERENT copy-out paths" in capsys.readouterr().err
    assert "dumped_copy_path" not in rg.read_ledger("acl-verify")["stages"][
        "tombstone_verified"]
    # ...and the resolve path it names (re-assert one path on the wrong stage)
    # clears the ambiguity
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "re-taken dump",
                  "--copied-out-to", "/archive/NEW.dump"])
    assert rc == 0
    assert rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                   acknowledge_store_wide=True, now=1796400000.0)[0] is True


def test_the_clear_form_cannot_bypass_the_stage_guard(capsys):
    """A clear aimed at the owning stage but passed with the wrong `--stage`
    used to succeed silently against a stage where no gate reads the field."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    led = rg.read_ledger("acl-verify")
    led["stages"]["dumped_verified"]["dumped_copy_path"] = "/archive/nobody-reads-this"
    rg.write_ledger("acl-verify", led)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "clear it",
                  "--dumped-copy-path", ""])
    assert rc == 2
    assert "read only on --stage tombstone_verified" in capsys.readouterr().err


def test_a_row_reserved_for_a_stage_that_reads_none_is_refused(capsys):
    """The same class as a copy-out on the wrong stage: `--row` on a stage whose
    gate reads no row reports `recorded` and leaves the field unread."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "frozen",
                  "--evidence", "frozen", "--row", '{"note": "nobody reads this"}'])
    assert rc == 2
    assert "no gate reads a row" in capsys.readouterr().err


def test_a_row_on_tombstone_verified_is_refused_because_nothing_reads_it(capsys):
    """MEASURED P2 (cycle 7): the previous commit allowed a row here while its
    own message said the gate reads the row from `tombstoned` — so it accepted a
    row no gate ever looks at and called it `recorded`."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "row recorded here",
                  "--row", '{"id": "g_NOT-THE-GRAPH", "kind": "nonsense"}'])
    assert rc == 2
    assert "recorded on `tombstoned`" in capsys.readouterr().err


def test_clearing_the_tombstone_row_disarms_the_purge(capsys):
    """MEASURED P1 (cycle 7): the clear form the tool prints as the remedy left
    `tombstone_verified` recorded with NO row, and the purge gate — which read
    the window only when a row happened to be there — then ARMED a store-wide
    purge with the window unmeasured."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    assert rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                   acknowledge_store_wide=True, now=1796400000.0)[0] is True
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "tombstoned",
                    "--evidence", "the namespace came back", "--row", ""]) == 0
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    assert "TOMBSTONE row" in why


def test_a_conflicted_ledger_can_still_be_repaired(capsys):
    """MEASURED P1 (cycle 7): the pre-write gate ran on the UNREPAIRED ledger, so
    once the two-copies conflict existed every `record` was refused — including
    the repair its own message named — leaving hand-editing as the only exit."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    led = rg.read_ledger("acl-verify")
    led["stages"]["tombstone_verified"]["dumped_copy_path"] = "/archive/OTHER.dump"
    rg.write_ledger("acl-verify", led)          # a ledger an older revision wrote
    # the repair the message names:
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "dumped_verified", "--evidence", "re-taken dump",
                  "--copied-out-to", "/archive/OTHER.dump"])
    assert rc == 0
    assert rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                   acknowledge_store_wide=True, now=1796400000.0)[0] is True


def test_purged_does_not_offer_a_clear_it_would_refuse(capsys):
    """MEASURED P2 (cycle 7): the refusal printed `--row '' to clear it` for
    `purged` too, where the clear is (rightly) refused — an unusable remedy is
    how an operator ends up hand-editing the ledger."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "first", "--row",
                    json.dumps(_purged_row())]) == 0
    rc = rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                  "--evidence", "second"])
    assert rc == 2
    assert "--row ''" not in capsys.readouterr().err


def test_a_peer_graph_with_conflicting_copies_blocks_the_store_wide_purge():
    """The store-wide purge erases a PEER's dump too, so a peer whose two
    copy-out fields disagree has no provable copy — fail-closed, like a peer
    with none."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    _seed_tombstone("live-v5", deleted_at=OLD_TS, copy_out=True)
    led = rg.read_ledger("live-v5")
    led["stages"]["tombstone_verified"]["dumped_copy_path"] = "/archive/OTHER.dump"
    rg.write_ledger("live-v5", led)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                      acknowledge_store_wide=True, now=1796400000.0)
    assert ok is False
    assert "live-v5" in why


def test_the_help_does_not_point_row_at_a_stage_that_refuses_it(capsys):
    """MEASURED P2 (cycle 8): the flag help still said "required for
    tombstone_verified" while that stage now refuses `--row` — a printed
    instruction the tool rejects, introduced by the commit that added the
    refusal."""
    with pytest.raises(SystemExit):
        rg.main(["record", "--help"])
    # ⛔ Join the wrapped lines: the usage line also contains "[--row ROW]", and
    # a text search over the raw output matches there first.
    row_help = " ".join(capsys.readouterr().out.split())
    assert "required for tombstone_verified" not in row_help
    assert "a row (tombstoned, purged)" in row_help
    # ⛔ and the CLEAR the help advertises must be SCOPED: offering it for
    # `purged` (where the gate refuses it) is the same unusable remedy.
    assert "tombstoned (the ONLY stage that accepts the clear form" in row_help


def test_the_help_clear_form_is_refused_nowhere_it_is_offered(capsys):
    """MEASURED P2 (cycle 10): the earlier version was named for this property
    and never read the help — its stages were hardcoded, so it could not fail if
    the help offered the clear somewhere it is refused.

    The claim is now TAKEN FROM the help: every stage the help's clear sentence
    names is tested for accepting a clear, and `purged` (which the help must not
    name) is tested for refusing one.
    """
    with pytest.raises(SystemExit):
        rg.main(["record", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    sentence = help_text.split("empty string to CLEAR", 1)[1].split(":")[0]
    # the claim, read out of the help rather than assumed
    assert "only stage" in sentence.lower(), sentence
    assert "tombstoned" in sentence, sentence
    assert "purged" not in sentence.split("(")[-1].replace(
        "a purged row can be re-supplied, never cleared", ""), sentence

    # ...and the stages it names actually behave that way
    rg.LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "tombstoned",
                    "--evidence", "clear", "--row", ""]) == 0
    assert "row_observed" not in rg.read_ledger("acl-verify")["stages"][
        "tombstoned"]
    capsys.readouterr()
    # a clear the help does NOT offer must be refused by the gate, not accepted
    rg.write_ledger("acl-verify", {"graph": "acl-verify", "stages": {
        "dumped": {}, "frozen": {}, "declared": {}, "rehomed": {},
        "dumped_verified": {"copied_out_to": "/a.dump"},
        "tombstoned": {"row_observed": {
            "kind": "custom", "status": "deleted", "deleted_at": OLD_TS,
            "purged_at": None}},
        "tombstone_verified": {}, "purged": {"row_observed": _purged_row()}}})
    assert rg.main(["record", "--graph", "acl-verify", "--stage", "purged",
                    "--evidence", "clear", "--row", ""]) == 2


def test_the_clear_form_cannot_bypass_the_row_owner_guard(capsys):
    """MEASURED P2 (cycle 8): `--row ''` is falsy, so the owner guard skipped it
    — reporting `recorded` for a clear on a stage that owns no row, which is the
    form an operator would use believing it DISARMS a pending purge."""
    _seed_tombstone("acl-verify", deleted_at=OLD_TS, copy_out=True)
    before = rg.read_ledger("acl-verify")
    rc = rg.main(["record", "--graph", "acl-verify", "--stage",
                  "tombstone_verified", "--evidence", "namespace came back",
                  "--row", ""])
    assert rc == 2
    assert "read only on" in capsys.readouterr().err
    assert rg.read_ledger("acl-verify") == before
    assert rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"),
                   acknowledge_store_wide=True, now=1796400000.0)[0] is True
