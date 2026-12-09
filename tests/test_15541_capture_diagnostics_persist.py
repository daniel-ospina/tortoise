"""#15541 — the capture diagnostic must still answer AFTER the response is gone.

#15473 built the block that answers *"why did this capture not relate two
contradictory claims?"* — the prior set the classifier was handed
(``consolidation``) beside the retrieval that fed it (``search``) — and
published it on the capture receipt. It was readable only by a caller holding
that response. Every investigation since has the opposite shape: someone
notices LATER that two claims coexist unwired, and asks why (measured
2026-12-07 on ``rt-Elderquay-b-1796686335``: the receipt carried it, the
session view carried nothing).

So this file pins the three things the issue's acceptance names, and nothing
else — not a matrix of extraction shapes, not a fixture per point kind:

1. **one object, two surfaces** — the receipt and ``GET /v1/sessions/<id>``
   return the SAME value for the same session (they are the same projection over
   the same witness, ``sdk._capture_diagnostics``);
2. **it is PERSISTED** — disposing every in-process SDK handle and re-reading
   still answers, so the value is on the stored session and not in a process
   cache. That is the actual bug, so it gets its own assertion;
3. **absent stays absent** — a session that never collected one reads ``null``
   on the view (never a fabricated ``{}``), and its receipt omits the key, so
   "not collected" cannot be mistaken for "collected and empty".

⛔ The served key is ``capture_diagnostics``, NOT ``diagnostics``. Measured at
this head: ``diagnostics`` on both capture receipts predates #15473 (#2335 WI-2)
and carries the RAW EXTRACTION ERROR strings (``_capture_resp_error_split``);
serving the #15473 block under that name would make one key mean two different
things on two surfaces. See ``sdk._CAPTURE_DIAGNOSTICS_KEY``.

Run: `TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
tests/test_15541_capture_diagnostics_persist.py -q`
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests._http_fixtures import _close_keepalive_anchors, patched_tortoise_sdk
from tortoise import hosted_api as _ha
from tortoise.hosted_api import app, get_current_org

_TEAM = {
    "org_id": "team-15541-diag", "tier": "free", "key_id": "k-15541",
    "legacy_full_access": True, "max_points": 100000, "max_sessions": None,
}

_CONV = [
    {"role": "user", "content": "we decided to ship the capture diagnostic"},
    {"role": "assistant", "content": "agreed — a diagnostic that expires is no diagnostic"},
    {"role": "user", "content": "so persist it with the session"},
]


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    """Never write into the developer's real ``$HOME`` (#3662 convention)."""
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Hosted TestClient on a temp graph, with the offline extraction seam on."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    with patched_tortoise_sdk(str(tmp_path / "c.db")):
        app.dependency_overrides[get_current_org] = lambda: dict(_TEAM)
        # ⛔ NO registry Team node is provisioned, deliberately. The capture path's
        # only registry write is the per-harness last-error state, which is a
        # MATCH…SET — a silent no-op without the node — and these tests never read
        # onboarding state. Creating it would add one more
        # `_make_sdk(namespace='registry')` residue to the sdk-privatisation
        # ratchet (`tools/sdk_privatise.py --check` counts them), i.e. a test
        # fixture paying a gate for nothing.
        with TestClient(app) as tc:
            yield tc


def _capture(client, session_id: str) -> dict:
    r = client.post("/v1/sessions", json={
        "conversation": _CONV, "harness": "claude", "session_id": session_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_session_view_serves_the_same_diagnostic_the_receipt_does(client):
    """Acceptance 1 — one object, two surfaces.

    FAILS while the diagnostic is write-time only: the receipt carries it and
    the session view serves nothing, which is the state the issue measured.
    """
    receipt = _capture(client, "s-15541-same")
    served = client.get("/v1/sessions/s-15541-same").json()

    assert "capture_diagnostics" in receipt, sorted(receipt)
    # The SAME object, by value — a reader must not be able to tell which
    # surface it came from. (A `{}` on either side would also satisfy equality,
    # so the content is asserted below and by the absent-arm test.)
    assert served["capture_diagnostics"] == receipt["capture_diagnostics"]

    # ...and it is the diagnostic, not an empty shell: the fixture's capture
    # adjudicates at least one candidate, so an empty block would be a wiring
    # defect rather than empty input.
    served_block = served["capture_diagnostics"]
    assert set(served_block) == {"search", "consolidation"}, served_block
    assert served_block["consolidation"]["candidates"], served_block
    # The prior set the classifier was handed rides with it — that number is
    # the whole first question of #15428 (`0` = retrieval, `N` + a declining
    # decision = the decision).
    assert "points" in served_block["consolidation"]["priors"], served_block


def test_the_diagnostic_survives_every_in_process_handle_being_disposed(client):
    """Acceptance 2 — persisted on the session, not held in memory.

    The proxy for a process restart: close and clear every SDK keepalive anchor,
    so the next read constructs a NEW projection over the SAME stored graph.
    Anything the write held only in a process cache is gone at that point.
    """
    receipt = _capture(client, "s-15541-restart")

    _close_keepalive_anchors(_ha)
    _ha._FALLBACK_KEEPALIVE.clear()

    served = client.get("/v1/sessions/s-15541-restart").json()
    assert served["capture_diagnostics"] == receipt["capture_diagnostics"]
    # The read really did go back to the store: the session's own outcome — also
    # written by the capture and also unreachable from a cache — is there too.
    assert served["extraction"]["status"] == "stored-and-processed", served["extraction"]


def test_an_absent_diagnostic_stays_absent_never_a_fabricated_object(
        client, monkeypatch, tmp_path):
    """Acceptance 3 — "not collected" and "collected and empty" must differ.

    A store-only capture (no provider, so no extraction lane ran) collects
    nothing. Its view reads ``null`` — the projection's own word for "not
    collected", the same one ``machine_id``/``model`` use — and its receipt
    OMITS the key, so neither surface fabricates a ``{}`` a reader would have to
    interpret.
    """
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    # Scrub every provider key the extraction path consumes, from the canonical
    # list rather than a hand-copy (an ambient key in the developer's shell
    # would otherwise make this arm run a real extraction).
    for k in (*_ha._LLM_PROVIDER_KEYS, "TORTOISE_SESSION_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    r = client.post("/v1/sessions", json={
        "conversation": _CONV, "harness": "claude", "session_id": "s-15541-none"})
    assert r.status_code == 200, r.text
    assert r.json()["extraction_mode"] == "no-provider", r.json()
    assert "capture_diagnostics" not in r.json(), r.json()

    served = client.get("/v1/sessions/s-15541-none").json()
    assert "capture_diagnostics" in served, sorted(served)
    assert served["capture_diagnostics"] is None, served["capture_diagnostics"]
