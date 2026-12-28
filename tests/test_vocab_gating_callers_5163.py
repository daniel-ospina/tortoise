"""#5163 — the three CALLERS that still compiled the catalog union after #2714.

#2714 gated the compile SEAMS (``compile_value_brief`` / ``compile_vocab``) on a
graph's installed pack set, but three callers kept passing no gate. This file
pins the gated behaviour of each, per the issue's table:

  1. ``compile_kind_index_spec`` — the classify-later kind INDEX (#1695), which
     the classifier retrieves over.
  2. ``validate_summary`` → ``_object_kind_vocab`` — the local S1 summary
     enforcer's objectKind set (a process-global memo, now gate-keyed).
  3. the hosted commit door (``POST /v1/sessions/commit``) — the WRITE GATE.

Before/after is the assertion itself: pre-#5163 caller 1 had no
``installed_namespaces`` parameter (the gated calls below raise TypeError) and
callers 2/3 read the process-global union, so every "rejected" case returned
the union's verdict (accepted).

Each test states the doctrine's two questions inline as ``FAIL-ON`` and
``REACHABLE``.

Sibling of ``tests/test_vocab_gating_by_graph.py`` (the SEAM tests, #2714):
this file tests the CALLERS; the seam tests remain the ones that pin the
compile itself.
"""
from __future__ import annotations

import os
import tempfile
import threading

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import numpy as np
import pytest

from tortoise.value_extractor import (
    _object_kind_vocab,
    compile_kind_index_spec,
    validate_summary,
)

DEV = "dev"
MARKETING = "marketing"
#: A real point kind per pack (so the asserts are about NAMESPACES, not a
#: declare-vs-kindDef distinction).
DEV_POINT = "dev:technicalDebt"
MARKETING_POINT = "marketing:contentPerformance"
#: A real kindDef'd object/document kind per pack (the enforcer's vocabulary).
DEV_OBJECT = "dev:code"
MARKETING_OBJECT = "marketing:campaign"

TEST_ORG_ID = "team-001"
TEST_TEAM = {
    "org_id": TEST_ORG_ID,
    "key_id": "test-key-001",
    "legacy_full_access": True,
    "tier": "free",
    "max_users": 1,
    "max_graphs": 1,
    "max_points": 10000,
    "max_api_keys": 2,
    "max_sessions": None,
}


def _ns(kind: str) -> str:
    return kind.split(":", 1)[0]


def _pack_kinds(spec: dict, ns: str) -> set[str]:
    return {k for k in spec if _ns(k) == ns}


def _clear_caches() -> None:
    """Reset the kind-spec memo between tests. The objectKind vocab memo
    needs no reset: post-#5163 it is keyed by the gate, so an entry can never
    be served to a differently-gated caller."""
    from tortoise.value_extractor import _clear_kind_spec_cache
    _clear_kind_spec_cache()


@pytest.fixture(autouse=True)
def _isolated_value_caches():
    """The gate-keyed memos must not leak between tests (a stale entry would
    make the gated/ungated contrast pass for the wrong reason)."""
    _clear_caches()
    yield
    _clear_caches()


class _NullEncoder:
    """Minimal encoder for building a KindIndex without the embedder (the
    index's ``kind_names`` are what this file inspects)."""

    def encode(self, texts):
        return np.zeros((len(texts), 3)), False


# ══════════════════════════════════════════════════════════════════════════
# 1. compile_kind_index_spec — the classify-later kind INDEX
# ══════════════════════════════════════════════════════════════════════════

class TestCaller1ClassifyLaterKindIndex:

    def test_gate_narrows_the_kind_index_spec(self):
        """The kind INDEX the classifier retrieves over must be gated.

        FAIL-ON: the spec ignores ``installed_namespaces`` (the pre-fix
        behaviour — the parameter did not exist), so the classifier can
        assign a kind from a pack the graph does not install.
        REACHABLE: the ungated catalog spec really carries
        ``marketing:*`` kindDefs and the gated one really keeps ``dev:*``.
        """
        ungated = compile_kind_index_spec()
        gated = compile_kind_index_spec(installed_namespaces={DEV})
        assert _pack_kinds(ungated, MARKETING), \
            "fixture: the union spec must carry marketing kinds"
        assert _pack_kinds(gated, MARKETING) == set(), \
            "a dev-only gate must drop every marketing kind from the index"
        # NOTE: use an OBJECT kind — a point-only kind (dev:technicalDebt) is
        # excluded from the index by design (FIX A, #1695); this test is
        # about the namespace gate, not the point-kind exclusion.
        assert DEV_OBJECT in gated, "the installed pack's kinds must survive"

    def test_gate_is_in_the_memo_key(self):
        """A gate-blind memo would serve the union spec to a gated caller.

        FAIL-ON: the memo key is the packs_dir alone, so populating the union
        first makes the gated call a memo hit (the #5163 warning: fixing the
        call is not enough if the memo still serves the ungated set).
        REACHABLE: the union compile is populated FIRST here, so the gated
        call is a genuine second lookup with a different gate.
        """
        union = compile_kind_index_spec()
        assert _pack_kinds(union, MARKETING)
        gated = compile_kind_index_spec(installed_namespaces={DEV})
        assert _pack_kinds(gated, MARKETING) == set(), \
            "the gated call was served the union's memoized spec"

    def test_gate_never_touches_the_core_sections(self):
        """An EMPTY gate still carries the core sections (core is never gated).

        FAIL-ON: the gate is applied to the core loops too, so a graph with
        no packs loses its core object kinds.
        REACHABLE: the core sections are non-empty in the real compile.
        """
        gated = compile_kind_index_spec(installed_namespaces=set())
        assert {"core:Project", "core:other"} <= set(gated)
        assert _pack_kinds(gated, MARKETING) == set()

    def test_classifier_index_omits_non_installed_kinds(self):
        """End-to-end at the classifier: the built index is gate-scoped.

        FAIL-ON: ``KindClassifier`` never forwards the gate, so its index
        carries the union's marketing kinds.
        REACHABLE: the index's ``kind_names`` are asserted to contain the
        installed pack's kind and to exclude the non-installed namespace, so
        both directions are observed on a non-empty index.
        """
        from tortoise.kind_classifier import KindClassifier
        clf = KindClassifier(encoder=_NullEncoder(),
                             installed_namespaces={DEV}, llm_tail=False)
        names = set(clf.index.kind_names)
        assert DEV_OBJECT in names
        assert not any(n.startswith(MARKETING + ":") for n in names), \
            "the classifier's index still offers a non-installed pack's kinds"


# ══════════════════════════════════════════════════════════════════════════
# 2. _object_kind_vocab / validate_summary — the S1 summary enforcer
# ══════════════════════════════════════════════════════════════════════════

class TestCaller2SummaryEnforcerGate:

    def test_object_kind_vocab_gate_excludes_non_installed(self):
        """The enforcer's objectKind set must be gate-scoped.

        FAIL-ON: ``_object_kind_vocab`` compiles the ungated brief, so a
        dev-only graph still accepts a ``marketing:*`` objectKind.
        REACHABLE: ``marketing:campaign`` is a real kindDef and the core
        forms remain present under the gate (both directions observed).
        """
        gated = _object_kind_vocab({DEV})
        assert MARKETING_OBJECT not in gated
        assert DEV_OBJECT in gated
        assert "core:Project" in gated and "Project" in gated

    def test_union_survives_a_gated_call_in_the_same_process(self):
        """The memo is PER GATE — a gated call must not poison the union.

        FAIL-ON: a single process-global memo slot, so the (gated) first call
        leaves the union caller without marketing kinds — or the reverse
        (the union is populated first and served to the gated caller). Both
        orders are exercised across this class and ``test_gate_is_in_the_memo_key``.
        REACHABLE: both sets are non-empty and genuinely differ.
        """
        gated = _object_kind_vocab(frozenset({DEV}))
        assert MARKETING_OBJECT not in gated
        union = _object_kind_vocab()
        assert MARKETING_OBJECT in union, \
            "the ungated caller was served the gated memo"

    def test_validate_summary_rejects_a_non_installed_object_kind(self):
        """The enforcer returns an objectKind error under the graph gate.

        FAIL-ON: ``validate_summary`` ignores its gate (and its existing
        ``vocab`` param), so a dev-only graph's summary passes a
        ``marketing:*`` objectKind.
        REACHABLE + POSITIVE CONTROL: the identical summary is ACCEPTED
        ungated, so the rejection is caused by the gate alone.
        """
        s = {"state": [{"name": "X", "objectKind": MARKETING_OBJECT}],
             "decisions": [], "logic": []}
        assert validate_summary(s) == []
        errs = validate_summary(s, installed_namespaces={DEV})
        assert any("objectKind" in e for e in errs), errs

    def test_validate_summary_accepts_installed_and_core(self):
        """The positive control: installed pack kinds + core still pass."""
        for kind in (DEV_OBJECT, "Project"):
            s = {"state": [{"name": "X", "objectKind": kind}],
                 "decisions": [], "logic": []}
            assert validate_summary(s, installed_namespaces={DEV}) == [], kind



class TestCaller2SdkV2GateOutage:
    """#5339 review (P2) — a graph outage must not RAISE out of the SDK's
    client-side Layer-1 pre-check, and must not WIDEN the gate either.

    ``_installed_namespaces_for_gate`` resolves the gate through
    ``pack_state.graph_installed_namespaces``, which RAISES on a
    bound-but-unreachable graph (its documented posture: an outage must never
    read as "no packs"). ``_commit_session_v2`` resolved it OUTSIDE any error
    handling, so a transient outage propagated a raw driver exception out of
    the public ``commit_session`` — breaking the method's own contract
    ("Errors are surfaced (ok=False) with the payload for inspection").

    The fix's fail-closed property is local: the recorded error makes
    ``errors`` non-empty, so the ``if errors or payload is None: return``
    above ``_post_commit`` returns the structured ``ok=False`` and nothing is
    sent. It is NOT mirrored from the sibling resolver call in
    ``extract_session_v2``: that one sets ``classify_later = False`` and
    continues the legacy pipeline, which ``extractor_v2.py`` labels an
    explicit FAIL-OPEN (the legacy master is ``master or
    build_master_list()`` — the WIDER vocabulary), not a fail-closed
    direction. ``installed_namespaces=None`` here means NO gate and would
    silently admit another pack's kinds, which is exactly what the guard
    prevents.

    FAIL-ON: the resolver raise escapes ``_commit_session_v2`` (and
    ``commit_session``), so the call raises instead of returning a result.
    REACHABLE: the graph handle IS bound (a real SDK), and the resolver is
    patched to raise exactly as an unreachable graph does.
    """

    @staticmethod
    def _outage_sdk(tmp_path):
        from tortoise.sdk import TortoiseSDK
        return TortoiseSDK(db_path=str(tmp_path / "g5339.db"),
                           namespace="test_g5339_v2")

    @staticmethod
    def _payload():
        """A Layer-1-VALID payload carrying ``marketing:contentPerformance`` —
        a kind the catalogue union ADMITS and a dev-only graph REJECTS. If the
        outage degraded to the union this payload would validate and POST,
        so the assertions below also pin the fail-closed direction."""
        from tests.test_commit_schema import _finalize, _point, _raw_payload
        return _finalize(_raw_payload(
            points=[_point(0, pointKind=MARKETING_POINT)], session_id="s5339"))


    def test_v2_gate_outage_is_non_fatal_directly(self, tmp_path, monkeypatch):
        """The same guarantee at ``_commit_session_v2`` — the method that
        resolves the gate — so a future wrapper around it cannot re-hide the
        raise."""
        import tortoise.extractor_v2 as ex_mod
        import tortoise.pack_manifest_store  # noqa: F401 — bind BEFORE the patch
        import tortoise.pack_state as ps_mod

        payload = self._payload()
        monkeypatch.setattr(ex_mod, "extract_session_v2",
                            lambda *a, **k: {"payload": payload, "errors": [],
                                             "warnings": []})

        def _unreachable(*a, **k):
            raise RuntimeError("graph unreachable (simulated outage)")
        monkeypatch.setattr(ps_mod, "graph_installed_namespaces", _unreachable)

        sdk = self._outage_sdk(tmp_path)
        out = sdk._commit_session_v2([{"role": "user", "content": "hi"}],
                                     "s5339", None, 50, "http://unused", "k")
        assert isinstance(out, dict), out
        assert out["ok"] is False, out
        assert any("gate resolution failed" in e for e in out["errors"]), \
            out["errors"]


class TestCaller2SdkV1GateOutage:
    """#5339 review round 2 (P1) — the v1 sibling of the outage guard.

    ⛔ RE-POINTED, not new. `#4282` retired the public `commit_session` door and
    deleted the two v1 tests that lived on it, but the v1 body survives
    privately as `TortoiseSDK._commit_session_v1` — so the branches below were
    left in the tree with nothing exercising them, including the one that keeps
    an unreadable pack gate from admitting another pack's kinds.

    The history matters because the branch is a regression guard, not a
    formality: `_commit_session_v1` resolved `_installed_namespaces_for_gate`
    OUTSIDE any error handling, so a bound-but-unreachable graph raised out of
    the public door on BOTH v1 routes (a direct `summary=` and the
    `extractor="v1"` route, which the wrapper used to pick). The base
    (`9c4788400`) had no resolver call in v1 at all, so this came in with the
    #5339 fix rather than pre-dating it.

    Fail-closed, same as v2: record the failure and return BEFORE the
    extraction/validation that would need the gate, so the result is a
    structured `ok=False` and nothing is POSTed. `installed = None` would mean
    NO gate (the catalog union) and would silently admit another pack's kinds,
    so the guard must never degrade to it.

    FAIL-ON: the resolver raise escapes `_commit_session_v1`.
    REACHABLE: the graph handle IS bound (a real SDK), and the resolver is
    patched to raise exactly as an unreachable graph does.
    """

    @staticmethod
    def _outage_sdk(tmp_path):
        from tortoise.sdk import TortoiseSDK
        return TortoiseSDK(db_path=str(tmp_path / "g5339_v1.db"),
                           namespace="test_g5339_v1")

    @staticmethod
    def _unreachable(monkeypatch):
        import tortoise.pack_state as ps_mod

        def _raise(*a, **k):
            raise RuntimeError("graph unreachable (simulated outage)")
        monkeypatch.setattr(ps_mod, "graph_installed_namespaces", _raise)

    @staticmethod
    def _no_post(monkeypatch):
        from tortoise import sdk as sdk_mod
        posted = []
        monkeypatch.setattr(sdk_mod, "_post_commit",
                            lambda *a, **k: posted.append(a) or {"ok": True})
        return posted

    def _assert_structured_outage(self, out, posted):
        assert isinstance(out, dict), out
        assert out["ok"] is False, out
        assert any("gate resolution failed" in e for e in out["errors"]), \
            out["errors"]
        # Fail-CLOSED: the union fallback would have admitted this payload
        # and reached the POST.
        assert posted == [], "an unreadable gate must not POST a payload"

    def test_v1_direct_summary_outage_returns_a_structured_result(
            self, tmp_path, monkeypatch):
        """Route 1: a caller-supplied ``summary=`` (the v1 direct path)."""
        self._unreachable(monkeypatch)
        posted = self._no_post(monkeypatch)
        sdk = self._outage_sdk(tmp_path)
        out = sdk._commit_session_v1(
            None, "s5339",
            {"session": {"summary": "S"},
             "state": [{"name": "artifact",
                        "objectKind": MARKETING_OBJECT}],
             "decisions": [], "logic": [], "issues": []},
            None, None, None, "http://unused", "k", "fail-closed")
        self._assert_structured_outage(out, posted)

    def test_v1_extractor_route_outage_returns_a_structured_result(
            self, tmp_path, monkeypatch):
        """Route 2: a raw conversation through the legacy v1 extractor."""
        from tests.test_extractor_v2 import MockModel

        self._unreachable(monkeypatch)
        posted = self._no_post(monkeypatch)
        sdk = self._outage_sdk(tmp_path)
        out = sdk._commit_session_v1(
            [{"role": "user", "content": "hi"}], "s5339", None, None,
            MockModel(
                lambda system, user: '{"entities": [], "events": [], '
                                    '"points": [], "operators": []}'),
            None, "http://unused", "k", "fail-closed")
        self._assert_structured_outage(out, posted)


# ══════════════════════════════════════════════════════════════════════════
# 3. The hosted commit door — the WRITE GATE
# ══════════════════════════════════════════════════════════════════════════

@pytest.fixture
def client():
    """TestClient with the auth override + a temp embedded DB (mirrors
    ``tests/test_commit_endpoint.py``)."""
    from fastapi.testclient import TestClient

    from tests._http_fixtures import patched_tortoise_sdk
    from tortoise.hosted_api import app, get_current_org

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        # Pre-warm the lazy embedding singleton OUTSIDE the request: the first
        # graph write embeds, and a cold model load INSIDE the request can
        # exceed the API's 10 s transport wait bound (504) — a harness
        # artifact, since this file tests the GATE and not the bound. A no-op
        # when the embeddings extra is absent (EmbeddingModel.get() → None).
        from tortoise.embeddings import EmbeddingModel
        EmbeddingModel.get()
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        with patched_tortoise_sdk(db_path), TestClient(app) as tc:
            # #9567 D12: STORE-BACK the stubbed org dict. Production's
            # `get_current_org` resolves it from the store, and the commit
            # lane's points door fills missing ALLOWANCE keys from
            # `quota.resolve_org_limits`, so a store-backed org is the branch
            # production takes. (A MISSING `:Team` row is NOT a refusal: since
            # review round 11 the fill leaves the dict unarmed on
            # `quota.OrgNotFoundError` — a cap cannot be armed from a record
            # that does not exist.)
            # `MERGE` with no properties (the `tests/test_hosted_api.py`
            # shape) leaves the resolved dict's caps untouched — the resolver
            # emits no allowance key — so what these tests assert still binds.
            import tortoise.hosted_api as _ha_mod
            _ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (t:Team {id:$id})", params={"id": TEST_ORG_ID})
            yield tc
        app.dependency_overrides.clear()


def _seed_install(namespace: str, *, status: str = "active") -> None:
    """Write ONE ``:PackInstall`` record into the tenant graph."""
    import tortoise.hosted_api as ha_mod
    sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
    sdk._get_proj().g.query(
        "MERGE (p:PackInstall {namespace: $ns}) "
        "SET p.version='0.0.0', p.status=$st, p.source='starter'",
        params={"ns": namespace, "st": status})


def _commit_payload(point_kind: str, session_id: str = "s1") -> dict:
    from tests.test_commit_schema import _finalize, _point, _raw_payload
    return _finalize(_raw_payload(
        points=[_point(0, pointKind=point_kind)], session_id=session_id))


def _post(client, payload: dict):
    return client.post("/v1/sessions/commit", json=payload)


class TestCaller3HostedCommitDoor:

    def test_door_rejects_a_non_installed_kind(self, client):
        """The live commit path must enforce per-graph approval (a 422).

        FAIL-ON: ``validate_payload_dict(raw)`` is called with ``vocab=None``,
        so Layer-1 uses the process-global union and ACCEPTS
        ``marketing:contentPerformance`` on a dev-only graph.
        REACHABLE: the seeded ``dev`` record is the only activation, the
        payload really carries the marketing point kind, and the positive
        control below really is accepted — so the 422 is caused by the gate.
        """
        _seed_install(DEV)
        r = _post(client, _commit_payload(MARKETING_POINT))
        assert r.status_code == 422, r.text
        body = r.json()["detail"]
        assert body.get("code") == "calibration_mismatch", body
        assert "points[0].pointKind" in body

    def test_door_accepts_an_installed_kind(self, client):
        """The positive control for the rejection above."""
        _seed_install(DEV)
        r = _post(client, _commit_payload(DEV_POINT))
        assert r.status_code == 200, r.text

    def test_door_reports_an_uninstalled_subject_pack_kind_as_subject_kind(
            self, client):
        """The refusal's `property` is the caller's catalog axis, not the
        approval-set answer: an uninstalled pack SUBJECT subtype
        (`product-strategy:customer`) must be named `subjectKind`, not
        re-labelled `objectKind` because its namespace was gated out."""
        from tests.test_commit_schema import _finalize, _raw_payload

        _seed_install(DEV)
        payload = _finalize(_raw_payload(
            points=[],
            entities=[{"name": "Acme", "kind": "product-strategy:customer",
                       "passes_frequency_gate": True}],
            session_id="s2"))
        r = _post(client, payload)
        assert r.status_code == 422, r.text
        body = r.json()["detail"]
        assert body.get("error_code") == "KIND_NAMESPACE_NOT_INSTALLED", body
        assert body.get("property") == "subjectKind", body

    def test_door_keeps_the_union_when_there_are_no_records(self, client):
        """#2714 indicator 3 at the door: no ``:PackInstall`` records ⇒ union.

        FAIL-ON: the door treats "no records" as an empty gate, breaking every
        pre-#318 / self-hosted / restored graph.
        REACHABLE: the docstring's contrast is the test above — the SAME
        marketing kind is 422'd once a (dev-only) record exists.
        """
        r = _post(client, _commit_payload(MARKETING_POINT))
        assert r.status_code == 200, r.text

    def test_door_keeps_a_namespace_already_in_the_data(self, client):
        """Indicator 2's back-compat clause: historical data stays writable.

        FAIL-ON: the door uses the record-only set, so a graph carrying
        ``marketing:campaign`` data under a dev-only install loses the
        ability to write marketing kinds.
        REACHABLE: a real ``objectKind='marketing:campaign'`` node is written
        into the graph, so the data union has a row to find.
        """
        import tortoise.hosted_api as ha_mod
        _seed_install(DEV)
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 's5163-historical', objectKind: $k})",
            params={"k": MARKETING_OBJECT})
        r = _post(client, _commit_payload(MARKETING_POINT))
        assert r.status_code == 200, r.text


class TestS5WritePathGateIsGraphScoped:
    """#5163 review (P1) — the S5 WRITE-PATH gate must be gated per graph.

    ``_object_kind_forms`` / ``_event_kind_forms`` are the gate the
    DIRECT-WRITE capture path uses (``execute_embed``), which never passes
    Layer-1 or the commit door. They OR the master's forms into a
    process-global set computed once from the DEFAULT packs with no
    ``installed_namespaces`` filter — so a graph with only ``dev:`` installed
    accepted ``marketing:*``, and the S5 repair gate left those kinds
    un-repaired. Same defect class as callers 1-3 (an unkeyed process-global
    memo whose premise is "packs are static per process"), reached through the
    fourth caller on the write path.

    FAIL-ON: the write gate unions every pack's declared kinds into the
    accepted set, so a dev-only graph accepts ``marketing:campaign``.
    REACHABLE: the S5 repair path calls these helpers with the master it is
    handed, and when that master came from ``build_master_list(sdk)`` it
    carries the graph's resolved installed set. NOTE (review finding, #5202):
    the SDK write entry points (``_commit_session_v2``, ``capture_session``)
    do NOT currently thread a gated master, so on those paths
    ``execute_embed`` still falls back to the ungated ``build_master_list()``.
    These tests pin the HELPER contract, not that wiring.
    """

    @staticmethod
    def _master(installed):
        """A master built the way the REAL path builds one: the brief gated on
        the graph's installed set, and the SAME set carried onto the master
        (``build_master_list(sdk)`` passes ``view["installed_namespaces"]``).

        ``None`` carries an explicit no-gate marker (a graph with no
        :PackInstall records); omitting the argument entirely leaves the key
        off (the default/ungated path).
        """
        from tortoise.extractor_v2 import _build_master_from_brief
        from tortoise.value_extractor import compile_value_brief
        return _build_master_from_brief(
            compile_value_brief(installed_namespaces=installed),
            installed_namespaces=installed)

    def test_dev_only_graph_excludes_another_packs_declared_kinds(self):
        from tortoise.extractor_v2 import _event_kind_forms, _object_kind_forms

        dev = self._master({DEV})

        obj = _object_kind_forms(dev)
        leaked = sorted(f for f in obj if f.startswith("marketing:"))
        assert not leaked, (
            "a dev-only graph must not accept another pack's declared object "
            f"kinds on the write path: {leaked[:6]}")

        ev = _event_kind_forms(dev)
        leaked_ev = sorted(f for f in ev if f.startswith("marketing:"))
        assert not leaked_ev, (
            f"...nor its declared event kinds: {leaked_ev[:6]}")

    def test_the_gate_still_admits_the_installed_pack(self):
        """The gate must not over-correct — the installed pack survives."""
        from tortoise.extractor_v2 import _object_kind_forms

        obj = _object_kind_forms(self._master({DEV}))
        assert [f for f in obj if f.startswith("dev:")], (
            "the INSTALLED pack's own kinds must survive the gate")

    def test_ungated_master_keeps_the_full_union(self):
        """``installed_namespaces=None`` means NO GATE, not an empty gate
        (the seam doctrine in tests/test_vocab_gating_by_graph.py) — so the
        ungated path stays byte-identical to pre-#5163 behaviour."""
        from tortoise.extractor_v2 import _object_kind_forms

        obj = _object_kind_forms(self._master(None))
        assert [f for f in obj if f.startswith("marketing:")], (
            "the ungated master must still carry every pack's kinds")

    def test_gate_cache_is_keyed_by_namespace_set_not_by_process(self):
        """Two graphs in ONE process must not share one gate.

        The discriminator has to come from the CACHE, not from the master:
        an earlier version of this test asserted on ``marketing:`` forms of a
        real ungated master, which carries them in its own ``pack_kinds``
        anyway — so it passed even against the unkeyed global (and, once
        ``_PACK_OBJECT_FORMS.clear()`` ran first at pre-fix code, it never
        recomputed at all). Both failures of that draft were the same mistake:
        no evidence the cache was consulted.

        So: synthetic masters whose ``pack_kinds`` declare exactly one
        namespace each, and a form that ONLY the pack-forms cache can supply
        (``dev:apispec`` / ``marketing:keyword`` are DECLARED kinds with no
        kindDef, so they never appear in ``pack_kinds``). Each call must then
        reflect its OWN gate; a process-global memo makes whichever call runs
        second inherit the first's union and fail on an assertion here — not
        on the container's type. The cache is deliberately NOT cleared.
        """
        from tortoise.extractor_v2 import _object_kind_forms

        sections = {"objects": {}, "subjects": {}, "points": {}, "events": {}}
        dev_master = dict(sections, pack_kinds={"dev:api": {}},
                          _installed_namespaces={"dev"})
        mkt_master = dict(sections, pack_kinds={"marketing:campaign": {}},
                          _installed_namespaces={"marketing"})

        dev_forms = {f.lower() for f in _object_kind_forms(dev_master)}
        mkt_forms = {f.lower() for f in _object_kind_forms(mkt_master)}

        # Each gate's cache-only form must be present for itself...
        assert "dev:apispec" in dev_forms, (
            "the dev gate's declared-kind form must come from the pack cache")
        assert "marketing:keyword" in mkt_forms, (
            "the marketing gate's declared-kind form must come from the pack cache")

        # ...and absent for the other. A process-global memo fails both.
        assert "dev:apispec" not in mkt_forms, (
            "a marketing-only graph must not inherit the dev graph's cached "
            "kinds — the cache is not keyed by the graph's namespace set")
        assert "marketing:keyword" not in dev_forms, (
            "a dev-only graph must not inherit the marketing graph's cached kinds")

    def test_a_kinddefs_less_namespace_is_still_gated_in(self):
        """Regression for the review's P2 — do NOT re-infer the gate from
        ``pack_kinds``.

        A namespace that declares kinds but has NO kindDefs contributes no
        ``pack_kinds`` key, so inferring the gate from that section DROPS it
        and over-gates its kinds: an allow-list filter denies what it cannot
        see. Meanwhile the classifier's graph-gated kind index still
        synthesises those declared kinds (FIX L), so classifier and write gate
        disagree. The carried, resolver-supplied gate is lossless.
        """
        from tortoise.extractor_v2 import _event_kind_forms, _object_kind_forms

        sections = {"objects": {}, "subjects": {}, "points": {}, "events": {}}
        # agent-ops is INSTALLED (carried gate) but leaves no pack_kinds keys —
        # and since #14936 it declares NO object kind of its own (`rule` is CORE
        # now), so the OBJECT leg uses marketing's `keyword` (a declared object
        # kind with no kindDef), which is the same lossy-section shape this test
        # pins. agent-ops still supplies the EVENT leg.
        m = dict(sections, pack_kinds={},
                 _installed_namespaces={"agent-ops", "marketing"})

        obj = {f.lower() for f in _object_kind_forms(m)}
        ev = {f.lower() for f in _event_kind_forms(m)}
        assert "marketing:keyword" in obj, (
            "an installed namespace with no kindDefs must still have its "
            "declared object kinds admitted — the gate may not be re-inferred "
            "from the lossy pack_kinds section")
        assert "agent-ops:rulerevised" in ev, (
            "...and its declared event kinds")
        # ...and it is still a gate: an uninstalled pack stays excluded.
        assert "dev:apispec" not in obj

    def test_a_master_without_the_carried_gate_is_ungated(self):
        """The default path (``build_master_list()``, no SDK) carries no gate
        key at all, so the forms are the catalogue union — byte-identical to
        pre-#5163. This is the back-compat arm of #2714 indicator 3."""
        from tortoise.extractor_v2 import (
            _build_master_from_brief,
            _object_kind_forms,
        )
        from tortoise.value_extractor import compile_value_brief

        m = _build_master_from_brief(compile_value_brief())
        assert "_installed_namespaces" not in m, (
            "the ungated path must not carry a gate key at all")
        obj = {f.lower() for f in _object_kind_forms(m)}
        assert "marketing:keyword" in obj, "the ungated path is the full union"
        assert "dev:apispec" in obj

    def test_gate_is_case_sensitive_like_the_other_seams(self):
        """#5339 review (P2): the S5 gate must compare the namespace the SAME
        way as the other three seams — RAW, not case-folded.

        ``_installed_pack_ns`` used to lower-case the gate while
        ``compile_value_brief`` / ``compile_kind_index_spec`` /
        ``compile_vocab`` compared the resolver's value verbatim. A
        mixed-case namespace in the graph's installed set is REACHABLE
        (``graph_kind_namespaces`` mines the prefix of an unvalidated
        ``objectKind``), so the S5 write gate was WIDER than the prompt and
        the door: a lowercase pack the other seams excluded was admitted here
        and left un-repaired.

        FAIL-ON: the S5 gate admits ``dev:*`` for a graph whose only marker
        is ``Dev`` while the brief excludes it (an allow-list filter must deny
        what it cannot see).
        REACHABLE: the assert compares the two seams directly, on the value
        the resolver actually returns.
        """
        from tortoise.extractor_v2 import _installed_pack_ns, _object_kind_forms

        mixed = self._master({"Dev"})
        assert _installed_pack_ns(mixed) == frozenset({"Dev:"}), (
            "the gate must carry the resolver's namespace verbatim")
        obj = _object_kind_forms(mixed)
        assert not [f for f in obj if f.lower().startswith("dev:")], (
            "a 'Dev'-only graph must not admit the lowercase dev: pack on the "
            "S5 write gate — the other seams compare RAW and exclude it")

        # ...and the canonical lowercase install still admits its pack.
        canonical = _object_kind_forms(self._master({"dev"}))
        assert [f for f in canonical if f.lower().startswith("dev:")], (
            "the canonical lowercase install must still be admitted")


class TestGateMemoIsBoundedAndThreadSafe:
    """#5339 review (P2): the gate memos are tenant-growable, so the cap must
    evict; and the evict-and-insert must be ATOMIC — the first cut's inline
    ``if len(d) >= cap: d.pop(next(iter(d)))`` was a check-then-act that raised
    ``KeyError`` out of the "the gate must never raise" S5 write-gate helpers
    under the capture pool's threads."""

    def test_lru_evicts_the_least_recently_used(self):
        from tortoise._gate_memo import GateMemo

        m = GateMemo(maxsize=3)
        for k in ("a", "b", "c"):
            m.put_if_absent(k, k.upper())
        assert m.get("a") == "A"  # refresh a's recency
        m.put_if_absent("d", "D")  # evicts the LRU (b)
        assert m.get("b") is None
        assert [m.get(k) for k in ("a", "c", "d")] == ["A", "C", "D"]
        assert len(m) == 3

    def test_put_if_absent_returns_the_stored_value(self):
        from tortoise._gate_memo import GateMemo

        m = GateMemo()
        assert m.put_if_absent("k", "first") == "first"
        assert m.put_if_absent("k", "second") == "first"
        assert m.get("k") == "first"

    def test_concurrent_evict_insert_never_raises(self):
        from tortoise._gate_memo import GateMemo

        m = GateMemo(maxsize=4)
        errors: list[str] = []

        def worker(n: int) -> None:
            try:
                for i in range(2000):
                    key = f"{n}-{i % 8}"
                    m.put_if_absent(key, key)
                    m.get(key)
            except Exception as e:
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, f"GateMemo raised under concurrency: {errors[:3]}"
        assert len(m) <= 4


# ══════════════════════════════════════════════════════════════════════════
# 4. The SDK v2 capture/commit doors — extraction master gating (#14910)
# ══════════════════════════════════════════════════════════════════════════

class TestCaller4SdkCaptureMaster:
    """#14910/#5163 — the SDK conversation-capture doors must compile the
    graph's GATED master, so the extractor is never offered kinds the graph's
    write gate will refuse.

    Measured on origin/main before this fix: a graph with an explicit empty
    pack set (`set_graph_packs(packs=[])`) still received the catalog-union S2
    prompt (``product-strategy:*``, ``gtm:*`` …), the model emitted
    ``product-strategy:customer``, and the write gate refused it with
    ``UnapprovedKindNamespace`` — losing the entity. The same defect hit the
    configured product-strategy profile (``gtm:deal`` refused).

    FAIL-ON (pre-fix): the prompt carries unapproved pack kinds and the
    prompt-reading mock emits one that the write gate refuses, so no Object is
    created and no prompt lacks the unapproved namespace.
    REACHABLE: the mock emits the kind ONLY when the prompt offers it, and the
    configured graph really has a narrowing selection, so both directions are
    observed on a non-empty capture.
    """

    @staticmethod
    def _mock(monkeypatch):
        """A prompt-reading v2 mock: emits the unapproved pack kind if the
        prompt offers it, else the core kind. Records every system prompt."""
        import json

        import tortoise.sdk as sdk_mod

        systems: list[str] = []

        class _PromptReadingMock:
            def complete(self, *, system: str, user: str,
                         max_tokens: int | None = None) -> str:
                systems.append(system)
                if "STORY SUMMARIZER" in system:
                    return "Acme is the launch customer."
                kind = ("product-strategy:customer"
                        if "product-strategy:customer" in system
                        else "core:organization")
                return json.dumps({
                    "entities": [{"name": "Acme", "kind": kind,
                                  "lifecycle": "created", "supersedes": None,
                                  "note": None}],
                    "events": [], "points": [], "operators": [],
                    "chain_notes": [], "link_before_create": [],
                })

        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _PromptReadingMock)
        return systems

    @staticmethod
    def _sdk(tmp_path):
        import uuid

        from tortoise.sdk import TortoiseSDK
        return TortoiseSDK(
            db_path=str(tmp_path / "g14910.db"),
            namespace=f"test_g14910_master_{uuid.uuid4().hex[:10]}",
        )

    @staticmethod
    def _entity_kinds(sdk):
        rows = sdk._get_proj().g.ro_query(
            "MATCH (n:Object) RETURN n.objectKind AS k "
            "UNION MATCH (n:Subject) RETURN n.subjectKind AS k").result_set
        return [r[0] for r in rows if r and r[0]]

    def test_core_only_graph_capture_prompt_excludes_pack_kinds(
            self, tmp_path, monkeypatch):
        from tortoise.pack_state import set_graph_packs
        systems = self._mock(monkeypatch)
        sdk = self._sdk(tmp_path)
        set_graph_packs(sdk, packs=[], updated_by="test")
        sdk._capture_session([{"role": "user",
                               "content": "Acme is the launch customer."}])
        joined = "\n".join(systems)
        assert "product-strategy:customer" not in joined, \
            "a core-only graph must not offer a pack kind in the capture prompt"
        assert "gtm:deal" not in joined
        assert "core:Project" in joined, \
            "the core vocabulary must still reach the prompt"
        assert "core:organization" in self._entity_kinds(sdk), \
            "the entity emitted from the gated prompt must survive the write gate"

    def test_product_strategy_graph_capture_prompt_is_narrowed_to_it(
            self, tmp_path, monkeypatch):
        from tortoise.pack_state import set_graph_packs
        systems = self._mock(monkeypatch)
        sdk = self._sdk(tmp_path)
        set_graph_packs(
            sdk,
            packs=[{"namespace": "product-strategy", "status": "active"}],
            updated_by="test")
        sdk._capture_session([{"role": "user",
                               "content": "Acme is the launch customer."}])
        joined = "\n".join(systems)
        assert "product-strategy:customer" in joined, \
            "the installed pack's kinds must reach the prompt"
        assert "gtm:icp" not in joined, \
            "an uninstalled pack's kind must not reach the prompt"
        assert "product-strategy:customer" in self._entity_kinds(sdk), \
            "the installed pack's entity must be written, not refused"

    def test_unconfigured_graph_keeps_the_union_fallback(
            self, tmp_path, monkeypatch):
        """#2714 indicator 3: no :PackInstall records and no selection marker
        still means the catalog union (byte-compatible with pre-#2714)."""
        systems = self._mock(monkeypatch)
        sdk = self._sdk(tmp_path)
        sdk._capture_session([{"role": "user",
                               "content": "Acme is the launch customer."}])
        assert "product-strategy:customer" in "\n".join(systems)

    def test_commit_v2_passes_the_gated_master(self, tmp_path, monkeypatch):
        """The sibling v2 commit door must thread the same gated master."""
        import tortoise.extractor_v2 as ex_mod
        from tortoise.pack_state import set_graph_packs

        seen: list[dict | None] = []

        def _fake_extract(model, conversation, **kw):
            seen.append(kw.get("master"))
            return {"payload": None, "errors": ["stop-before-post"],
                    "warnings": [], "stats": {}}

        monkeypatch.setattr(ex_mod, "extract_session_v2", _fake_extract)
        sdk = self._sdk(tmp_path)
        set_graph_packs(sdk, packs=[], updated_by="test")
        out = sdk._commit_session_v2(
            [{"role": "user", "content": "hi"}], "s14910", None, 50,
            "http://unused", "k")
        assert out["ok"] is False and seen
        master = seen[0]
        assert master is not None, "the commit door must pass a master"
        assert "product-strategy:customer" not in master.get("pack_kinds", {}), \
            "a core-only graph's commit prompt must not carry pack kinds"
        assert master.get("objects"), "the core vocabulary must survive"


# ══════════════════════════════════════════════════════════════════════════
# 5. #5163 residual — the kind→layer lookup (kind_layers) was catalog-union
# ══════════════════════════════════════════════════════════════════════════

class TestCaller5KindLayerLookupGate:
    """`kind_layers.section_of` / `entity_route` must honor the graph's
    installed-pack set (#5163). The class + routing helpers default to the
    catalog union (None), and the write doors pass the graph's set so a kind
    from a pack the graph does not install cannot decide a node's label."""

    def test_section_and_route_are_gated_by_installed_namespaces(self):
        from tortoise.kind_layers import entity_route, section_of

        # Fixture premise: the catalog union really carries these pack kinds
        # (both a pack object kind and a pack subject kind).
        assert section_of("marketing:campaign") == "objects"
        assert entity_route("marketing:campaign") == "object"
        assert entity_route("product-strategy:customer") == "subject"

        # A dev-only graph's partition excludes both uninstalled packs.
        assert section_of("marketing:campaign", installed_namespaces={DEV}) is None
        assert entity_route("marketing:campaign",
                            installed_namespaces={DEV}) is None
        assert entity_route("product-strategy:customer",
                            installed_namespaces={DEV}) is None

        # Installing the owning pack restores the answer; core is never gated.
        assert entity_route("marketing:campaign",
                            installed_namespaces={MARKETING}) == "object"
        assert entity_route("product-strategy:customer",
                            installed_namespaces={"product-strategy"}) == "subject"
        assert entity_route("core:team", installed_namespaces=set()) == "subject"

    def test_the_sdk_router_does_not_refile_an_uninstalled_packs_kind(self):
        from tortoise.kind_layers import declared_layers, routing_layers
        from tortoise.sdk import _kind_layer_note

        # Ungated (catalog union) the marketing object kind routes a subject
        # write to the object layer — the pre-fix behavior.
        assert routing_layers("marketing:campaign") == frozenset({"object"})
        door, note = _kind_layer_note("subject",
                                      {"objectKind": "marketing:campaign"})
        assert door == "object"
        assert note and note["code"] == "kind_layer_routed"

        # With the graph's gate the uninstalled kind contributes nothing, so
        # the write keeps the layer the caller asked for and is not re-filed.
        assert declared_layers(
            "marketing:campaign", installed_namespaces={DEV}) == frozenset()
        door, note = _kind_layer_note(
            "subject", {"objectKind": "marketing:campaign"},
            installed_namespaces={DEV})
        assert door == "subject"
        assert note is None
        # The installed-namespace gate is per graph: installing marketing
        # restores the routing decision for THAT graph only.
        door, note = _kind_layer_note(
            "subject", {"objectKind": "marketing:campaign"},
            installed_namespaces={MARKETING})
        assert door == "object"

    def test_sdk_write_door_refuses_under_the_declared_property(self, tmp_path):
        """The door's own refusal must name the property the caller wrote.

        Before the gate reached `_kind_layer_note`, the subject write below was
        re-filed to `objectKind` BEFORE the approval gate refused it — a label
        decision made from vocabulary this graph never installed. FAIL-ON: the
        refusal's `objectKind='marketing:campaign'` spelling; REACHABLE: an
        actual embedded SDK graph narrowed to `dev` via `set_graph_packs`.
        """
        from tortoise.pack_state import set_graph_packs
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(db_path=str(tmp_path / "gate5163.db"),
                          namespace="test_gate_5163")
        try:
            set_graph_packs(sdk, packs=[{"namespace": DEV}],
                            expected_revision=0, updated_by="test")
            with pytest.raises(Exception) as exc:
                sdk.create_entity("subject", "Campaign Beta",
                                  subjectKind=MARKETING_OBJECT)
            msg = str(exc.value)
            assert "subjectKind='marketing:campaign'" in msg, msg
            assert "objectKind='marketing:campaign'" not in msg, msg
            # Nothing was stored (the refusal is pre-write).
            rows = sdk._get_proj().g.query(
                "MATCH (n:Subject) WHERE n.name = 'Campaign Beta' "
                "RETURN count(n)").result_set
            assert rows and rows[0][0] == 0
        finally:
            sdk.close()

    def test_validate_bundle_does_not_pay_a_graph_scan_per_core_entity(
            self, tmp_path, monkeypatch):
        """The bundle validator must not run the O(nodes) pack scan per item
        for core kinds — the gate is resolved at most once and only when an
        item actually names a pack kind."""
        import tortoise.pack_state as ps
        from tortoise.pack_state import set_graph_packs
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(db_path=str(tmp_path / "bundle_gate.db"),
                          namespace="test_bundle_gate_5163")
        try:
            set_graph_packs(sdk, packs=[{"namespace": DEV}],
                            expected_revision=0, updated_by="test")
            calls: list[int] = []
            real = ps.graph_kind_namespaces

            def _counting(g):
                calls.append(1)
                return real(g)

            monkeypatch.setattr(ps, "graph_kind_namespaces", _counting)
            bundle = {"entities": [
                {"type": "object", "name": f"Entity {i}",
                 "objectKind": "core:Project"}
                for i in range(10)]}
            sdk._validate_bundle(bundle)
            assert calls == [], f"core-only bundle paid {len(calls)} graph scans"
            # The pack-kind half: the gate is resolved ONCE per bundle (not
            # per item) — a mutant resolving it per item makes this 3.
            calls.clear()
            pack_bundle = {"entities": [
                {"type": "object", "name": f"Code {i}",
                 "objectKind": "dev:code"}
                for i in range(3)]}
            sdk._validate_bundle(pack_bundle)
            assert len(calls) == 1, (
                f"pack-kind bundle paid {len(calls)} graph scans, expected 1")
        finally:
            sdk.close()

    def test_validate_bundle_stays_fail_open_on_a_raising_kind_probe(
            self, tmp_path):
        """The advisory gate probe must not refuse/raise a bundle write (#1934).

        `_landing_entity_label` wraps its relay in try/except so a raising
        `__str__` on a layer-kind value falls back to the declared label; the
        gate check must share that fail-open posture.
        """
        from tortoise.pack_state import set_graph_packs
        from tortoise.sdk import TortoiseSDK

        class _BadStr:
            def __str__(self):
                raise RuntimeError("boom")

        class _BadStrip(str):
            def strip(self):
                raise RuntimeError("strip-boom")

        sdk = TortoiseSDK(db_path=str(tmp_path / "bundle_badstr.db"),
                          namespace="test_bundle_badstr_5163")
        try:
            set_graph_packs(sdk, packs=[{"namespace": DEV}],
                            expected_revision=0, updated_by="test")
            violations = sdk._validate_bundle({
                "entities": [{"type": "object", "name": "E1",
                              "objectKind": _BadStr()}],
            })
            assert isinstance(violations, list)
            # The ref/connection path reaches `_bundle_endpoint_identities`,
            # which must stay fail-open on the same raising kind too.
            # The snake spelling preserves the str subclass through the relay,
            # so this exercises the `_props_name_pack_kind` guard itself.
            for _kind_key, _bad_kind in (
                    ("objectKind", _BadStr()),
                    ("object_kind", _BadStrip("dev:code"))):
                violations = sdk._validate_bundle({
                    "points": [
                        {"ref": "p1", "content": "claim one"},
                        {"ref": "p2", "content": "claim two"},
                    ],
                    "entities": [{"ref": "e1", "type": "object", "name": "E1",
                                  _kind_key: _bad_kind,
                                  "canonical_name": "Acme Corp"}],
                    "connections": [
                        {"from": "e1", "to": "p1", "operator": "IMPL"},
                        {"from": "e1", "to": "p2", "operator": "IMPL"},
                    ],
                })
                assert isinstance(violations, list)
        finally:
            sdk.close()
