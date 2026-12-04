#!/usr/bin/env python3
"""The #15138 retirement ORDER, enforced — the refusals are the safety property.

`docs/ops/graph-retirement-plan-15138.md` states the order in prose:
``freeze → dump → declare → re-home → tombstone → verify → purge``.

Prose cannot refuse. These tests pin the four gates that must hold, because each
one has a measured failure behind it:

1. **`live-v4` cannot be tombstoned** — owner ruling 2026-11-07 (`#11469`) holds
   it until `#10175` step 5, and the only route off is a REOPEN (the tool demands
   the reopen's URL). Retiring it silently would reverse a recorded decision.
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


# ── 1. the hold is in code ─────────────────────────────────────────────

def test_live_v4_tombstone_is_refused_without_a_reopen():
    led = rg.read_ledger("live-v4")
    ok, why = rg.gate("live-v4", "tombstoned", led)
    assert ok is False
    assert "HELD" in why and "#11469" in why
    assert "--reopen-11469" in why


def test_live_v4_purge_is_refused_too():
    ok, why = rg.gate("live-v4", "purged", rg.read_ledger("live-v4"))
    assert ok is False
    assert "#11469" in why


def test_a_reopen_url_does_not_by_itself_satisfy_the_preconditions():
    """Passing the reopen bypasses the HOLD, never the ORDER."""
    ok, why = rg.gate("live-v4", "tombstoned", rg.read_ledger("live-v4"),
                      reopen_11469="https://github.com/x/y/issues/11469#c1")
    assert ok is False
    assert "dumped_verified" in why  # the order still applies


def test_live_v4_freeze_and_dump_are_allowed():
    """The hold blocks tombstone/purge — NOT the freeze or the insurance copy."""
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

def test_purge_is_refused_until_the_dump_is_copied_out():
    _run_all_until("acl-verify", "tombstone_verified")  # no copied_out_to
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"))
    assert ok is False
    assert "COPIED OUT" in why


def test_purge_proceeds_once_the_copy_is_recorded():
    led = rg.read_ledger("acl-verify")
    led.setdefault("stages", {})
    for s in rg.STAGES[:-1]:
        led["stages"][s] = {"evidence": "seeded"}
    led["stages"]["dumped_verified"]["copied_out_to"] = "/mnt/archive/acl.dump"
    rg.write_ledger("acl-verify", led)
    ok, why = rg.gate("acl-verify", "purged", rg.read_ledger("acl-verify"))
    assert ok is True, why


# ── the CLI: refusals exit 2, the dry run never sends ──────────────────

def test_cli_refuses_live_v4_tombstone_with_exit_2(capsys):
    rc = rg.main(["tombstone", "--graph", "live-v4", "--execute"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "HELD" in err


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


def test_the_plan_rendering_names_the_hold_and_the_state(capsys):
    rc = rg.main(["plan"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "acl-verify" in out and "live-v4" in out
    assert "HOLD" in out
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


def test_every_hold_names_real_stages():
    """MEASURED BUG, now pinned: the hold listed ("tombstone", "purge") — the
    VERB names — while the gate compares against STAGE names ("tombstoned",
    "purged"). The hold then never fired, and a held graph was refused only by
    the weaker "not a retirement candidate" branch, with no reopen route named.
    A gate whose condition can never be true is an inert enforcer."""
    for graph, spec in rg.GRAPHS.items():
        hold = spec.get("hold")
        if not hold:
            continue
        for blocked in hold["blocks"]:
            assert blocked in rg.STAGES, (
                f"{graph}'s hold names {blocked!r}, which is not a stage — the "
                f"hold would never fire")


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


def test_the_retirement_order_excludes_the_held_graph():
    assert "live-v4" not in rg.RETIREMENT_ORDER
    assert rg.RETIREMENT_ORDER[0] == "acl-verify"
    assert all(g in rg.GRAPHS for g in rg.RETIREMENT_ORDER)
