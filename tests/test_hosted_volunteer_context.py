"""Hosted POST /v1/context integration tests (issue #2103 — S9 → E2E-9).

Docker lane (real FalkorDB via the hermetic session graph redirect). Auth-
override style mirrors tests/test_hosted_api.py; the R0 two-teams/two-keys
isolation test uses the REAL registry auth path with provision_test_user
(never a mock), per the #2083 test-registry fixture contract.

Surfaces: fail-closed auth (401/403, 0 cross-team), 422 out-of-contract,
fail-open content (assembly_error/timeout — never 503 on the read path),
zero-LLM, statelessness (0 new nodes on re-POST), SDK/HTTP deep-equal
parity, GET vs POST /v1/context non-collision, 429 backoff contract.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
import time

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tortoise.hosted_api import (
    app,
    get_current_org,
    get_current_org_gated,
)
from tortoise.sdk import TortoiseSDK

TEST_ORG_ID = "team-001"

#: This module now pays a REAL-EMBEDDER cold load, in one module-scoped fixture
#: (below), and that load is the reason for this budget. The suite's per-item
#: default is 300 s (``--timeout=300`` in python-ci.yml); a measured
#: ``bge-small``-class load is ~57 s on an idle runner and **135.59 s** on this
#: project's own dev box — and on a box saturated by parallel lanes it crosses
#: 300 s outright, which kills the WARM-UP inside setup and errors all sixteen
#: tests before one of them runs (observed 2026-11-28 at load 26-34: `16 errors`,
#: every one `Failed: Timeout (>300.0s)` at ``ERROR at setup of …``). 600 s is
#: the budget the repository already gives real-embedder modules
#: (``tests/eval/retrieval/test_integration.py``: `pytestmark =
#: pytest.mark.timeout(600)  # real-embedder tests load bge-small`), and it is
#: deliberately just 2x: ``EmbeddingModel.get()`` carries its own
#: ``_LOAD_TIMEOUT_S`` = 300 s cap, so the loader's own bound still fires first
#: and the fixture cannot outlive this one.
#:
#: ⛔ Not a licence for a hanging test: the assertions in this file are
#: themselves wall-clock bounded (2.4 s ceiling, ``test_hard_ceiling_never_hangs_caller``),
#: so a slower outer watchdog changes no outcome — it only stops the SETUP
#: being mistaken for the failure.
pytestmark = pytest.mark.timeout(600)


# ── hermetic read-path warm-up (#3083) ────────────────────────────────────

@pytest.fixture(scope="module", autouse=True)
def _warm_read_path():
    """Pay the embedder's cold load ONCE, outside every asserted request.

    The read path's hard ceiling is ``SLO_MS * 8 / 1000`` = **2.4 s**
    (``SLO_MS`` in ``tortoise/volunteer.py``, applied as
    ``timeout=SLO_MS * 8 / 1000.0`` inside ``hosted_api.volunteer_context``;
    a breach returns the fail-open empty block with
    ``degraded_reason='timeout'``).  The suite pins
    ``TORTOISE_EMBEDDER_WARMUP=0`` for the whole session
    (``tests/conftest.py:86``), and under that declared opt-out the read
    keeps the **pre-#13528 synchronous contract** — it blocks on
    ``EmbeddingModel.get()`` instead of taking the non-blocking arm
    (``tests/test_13528_read_never_blocks_on_embedder.py:428``).  So the
    FIRST read in a process pays the whole model load INSIDE the 2.4 s
    ceiling and degrades.

    That made this file's two plain-read tests order-dependent, which is
    exactly #3083: ``test_clean_empty_and_courtesy`` passes when a seeding
    test ran first in the same process (it loads the model outside the
    ceiling) and fails when it is the process's first read — a lone-file run,
    a ``-k`` selection, a dev machine.  Measured at ``31a320e392``:

      * isolated ``test_clean_empty_and_courtesy`` →
        ``assert {'degraded_reason': 'timeout'} == {'degraded_reason': None}``;
      * cold ``EmbeddingModel.get()`` **135.59 s**, then
        ``sdk._volunteer_context(...)`` **0.19-0.21 s**, twice.

    The model is class-cached (``cls._instance``), so ONE explicit load here
    makes every later read fast and the assertions about the *contract* stop
    being assertions about whose request happened to be first.  ``warm_up``
    is the declared non-raising entry point (it returns False when the vector
    leg cannot run — a keyword-only read is fast either way, so an absent
    ``embeddings`` extra needs no special case).
    """
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel.warm_up()
    yield


# ── fixtures (auth-override lane, mirrors test_hosted_api) ─────────────────

@contextlib.contextmanager
def _sdk_lane(db_path: str):
    """Pin every SDK the hosted path opens to one throwaway db (never the
    developer's ambient graph), and hand back the module.

    Shared by the ``client`` fixture and by tests that build their own
    FastAPI app: a lane that does not take it opens whatever graph the box
    happens to have, which makes the request cost — and its content — a
    property of the machine (#3083).
    """
    import tortoise.hosted_api as ha_mod

    _orig_init = ha_mod.TortoiseSDK.__init__

    def _patched_init(self, db_path_arg=None, *, namespace=None,
                      graph_name=None, **kwargs):
        _orig_init(self, db_path, namespace=namespace, graph_name=graph_name)

    ha_mod.TortoiseSDK.__init__ = _patched_init
    os.environ["TORTOISE_DB_PATH"] = db_path
    ha_mod._FALLBACK_KEEPALIVE.clear()
    try:
        yield ha_mod
    finally:
        os.environ.pop("TORTOISE_DB_PATH", None)
        ha_mod.TortoiseSDK.__init__ = _orig_init


@pytest.fixture
def client():
    with tempfile.TemporaryDirectory() as tmpdir:
        app.dependency_overrides[get_current_org] = lambda: dict(
            {"org_id": TEST_ORG_ID, "tier": "free", "key_id": None})
        try:
            with (_sdk_lane(os.path.join(tmpdir, "test.db")),
                  TestClient(app) as tc):
                yield tc
        finally:
            app.dependency_overrides.clear()


def _seed_team_sdk(org_id: str = TEST_ORG_ID) -> TortoiseSDK:
    """Open the same lane's team SDK for direct seeding."""
    import tortoise.hosted_api as ha_mod
    return ha_mod._make_sdk(namespace=org_id)


def _plant_contested(sdk, content: str, counter_content: str) -> str:
    proj = sdk._get_proj()
    ev = sdk._create_point("evidence", f"{content} [supporting record]")
    claim = sdk._create_point("statement", content)
    sdk._create_operator("IMPL", ev["id"], [claim["id"]])
    counter = sdk._create_point("statement", counter_content)
    sdk._create_operator("NAND", counter["id"], [claim["id"]])
    for pid, a, b in ((claim["id"], 2.0, 0.7), (ev["id"], 12.0, 1.0),
                      (counter["id"], 10.0, 1.0)):
        mean = round(a / (a + b), 4)
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.confidence=$c, "
            "n.posterior_alpha=$a, n.posterior_beta=$b",
            params={"id": pid, "a": a, "b": b, "c": mean})
    return claim["id"]


def _window(text: str) -> list[dict]:
    return [{"role": "user", "content": text}]


def _context(client, payload: dict, *, headers: dict | None = None,
             attempts: int = 6):
    """POST /v1/context, retrying a FAIL-OPEN degraded read (#3083).

    The read path's hard ceiling is 2.4 s and a breach is the documented
    fail-open shape — 200 with the empty block and ``degraded_reason='timeout'``
    — so a content assertion made on ONE request is partly an assertion about
    the box's speed. Measured on this file's own real-auth lane with a warm
    embedder: **1.59 s** for the first read, **0.88-0.89 s** after, against that
    2.4 s ceiling; a loaded box crosses it and empties a perfectly healthy
    response (observed here: ``test_two_teams_two_keys_zero_cross_team`` →
    ``assert a_claim in a_ids`` failing with ``[]``, and
    ``test_sdk_http_deep_equal_parity`` degrading on the HTTP leg while the
    direct SDK call on the same graph succeeded).

    The retry is the caller's own documented remedy — the read path is
    stateless (``re-POST the same session_id adds 0 graph nodes``) and a 429 is
    "client backoff, not a hard failure" — and it is BOUNDED, so a genuinely
    broken read still fails, on the last response, with its
    ``degraded_reason`` in hand. The backoff GROWS (0.5 s doubling to 8 s,
    ~15 s over six attempts) on purpose: the state being absorbed is a window —
    a cold embedder load, or a box whose CPU is saturated by other lanes — so
    an immediate re-POST lands inside the same window and buys nothing. 15 s
    against the suite's 300 s per-item budget is safe.

    Status-only assertions never need this: use the plain POST there, and use
    the plain POST in the degrade tests, which ASSERT the degraded shape.

    ⛔ A retry that ends degraded returns the EMPTY block (``pointers``/
    ``why``/``surfaced`` = ``[]``, ``block`` = ``""``), and an empty response
    satisfies any assertion of the form "it is 200", "both are equal", "no
    nodes were written" or "X is not in the ids". So a caller whose assertions
    an empty block would pass MUST also assert ``degraded_reason is None`` —
    otherwise the retry turns a dead read into a vacuous pass (the false-PASS
    class this repository classifies as A; a cross-team isolation assertion
    reading ``assert a_claim not in []`` is the worst case of it).
    """
    delay = 0.5
    r = client.post("/v1/context", json=payload, headers=headers)
    for _ in range(attempts - 1):
        if r.status_code != 200 or r.json().get("degraded_reason") != "timeout":
            break
        time.sleep(delay)
        delay = min(delay * 2, 8.0)
        r = client.post("/v1/context", json=payload, headers=headers)
    return r


def _count_nodes(sdk) -> int:
    rows = sdk._get_proj().g.query("MATCH (n) RETURN count(n)").result_set
    return int(rows[0][0]) if rows else 0


def _assert_deep_equal_contract(a: dict, b: dict) -> None:
    """SDK/HTTP parity — deep-equal on the canonicalized parsed contract
    fields (order-insensitive per field lists), not byte identity."""
    assert set(a) == set(b) == {"pointers", "why", "surfaced", "block",
                                "degraded_reason"}
    for key in ("pointers", "why", "surfaced"):
        assert sorted(a[key], key=repr) == sorted(b[key], key=repr), key
    assert a["block"] == b["block"]
    assert a["degraded_reason"] == b["degraded_reason"]


# ── E2E-9 1a content delivery (contested) + contract shape ─────────────────

def test_post_v1_context_contested_content_and_shape(client):
    sdk = _seed_team_sdk()
    claim = _plant_contested(
        sdk,
        "Acme security review was due May 1 and has not shipped",
        "Acme security review shipped on April 30 per the release log",
    )
    r = _context(client, {
        "window": _window("What is the status of the Acme security review? "
                          "Has it shipped?"),
        "session_id": "sess_http_acme", "why": True,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["degraded_reason"] is None
    ids = [p["id"] for p in body["pointers"]]
    assert claim in ids, ids
    entry = next(w for w in body["why"] if w["point_id"] == claim)
    assert entry["ep"]["contested"] is True
    assert entry["ep"]["variance"] > 0.04
    assert "nand" in [d["kind"] for d in entry["dig_deeper"]]
    assert len(body["surfaced"]) == len(body["pointers"])
    assert len(body["block"].encode("utf-8")) <= 8 * 1024
    assert f"point/{claim}" in body["block"]


def test_clean_empty_and_courtesy(client):
    r = _context(client, {"window": _window(
        "What is the status of the Orion migration?")})
    assert r.status_code == 200
    assert r.json() == {"pointers": [], "why": [], "surfaced": [],
                        "block": "", "degraded_reason": None}
    r2 = _context(client, {"window": _window(
        "Thanks, that helps a lot.")})
    assert r2.json()["degraded_reason"] is None and r2.json()["pointers"] == []


# ── Statelessness / determinism / zero-LLM ─────────────────────────────────

def test_repost_same_session_identical_and_zero_new_nodes(client):
    sdk = _seed_team_sdk()
    _plant_contested(sdk, "Harborlight allocation doubles next round",
                     "Orlando opposes the Harborlight increase")
    payload = {"window": _window("What did we decide about Harborlight's "
                                 "allocation?"),
               "session_id": "sess_idem", "why": True}
    before = _count_nodes(sdk)
    r1 = _context(client, payload)
    r2 = _context(client, payload)
    assert r1.status_code == r2.status_code == 200
    # A DEGRADED read is 200 + the empty block, and two identical empty blocks
    # satisfy both assertions below (and write no nodes) — so the healthy-read
    # precondition has to be named, or this test is green on a dead read.
    assert r1.json()["degraded_reason"] is None, r1.json()
    assert r1.json() == r2.json()
    assert _count_nodes(sdk) == before  # 0 new graph nodes


def test_zero_llm_read_path(client, monkeypatch):
    for k in list(os.environ):
        if k.endswith("_API_KEY") or k in (
                "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(k, raising=False)
    sdk = _seed_team_sdk()
    _plant_contested(sdk, "Widget Co closes escrow Friday",
                     "Widget Co escrow slipped a week")
    r = _context(client, {
        "window": _window("When does the Widget Co escrow close?"),
        "session_id": "sess_zero_http", "why": True})
    assert r.status_code == 200
    assert r.json()["degraded_reason"] is None
    assert r.json()["pointers"]


def test_sdk_http_deep_equal_parity(client):
    sdk = _seed_team_sdk()
    _plant_contested(sdk, "Lumen canary ships to five percent",
                     "Lumen canary is gated behind the SLO fix")
    window = _window("Is the Lumen canary shipping to five percent yet?")
    sdk_r = sdk._volunteer_context(window, session_id="sess_par",
                                  prior_context=None, why=True)
    http_r = _context(client, {
        "window": window, "session_id": "sess_par", "why": True,
    }).json()
    assert http_r["degraded_reason"] is None
    _assert_deep_equal_contract(sdk_r, http_r)


def test_get_vs_post_context_never_collide(client):
    """GET /v1/context (session-start digest) and POST /v1/context (the
    reflex) are distinct routes with distinct semantics (named failure
    mode)."""
    from fastapi.routing import APIRoute
    ctx_routes = [r for r in app.routes
                  if isinstance(r, APIRoute) and r.path == "/v1/context"]
    methods = sorted({m for r in ctx_routes for m in (r.methods or [])})
    assert "GET" in methods and "POST" in methods, methods
    g = client.get("/v1/context")
    assert g.status_code == 200
    # The GET digest shape (session_context) is NOT the reflex contract.
    assert "pointers" not in g.json()
    p = _context(client, {"window": _window(
        "What do you remember from last session?")})
    assert p.status_code == 200
    # The shape is the same on a degraded 200, so name the healthy read.
    assert p.json()["degraded_reason"] is None, p.json()
    assert set(p.json()) == {"pointers", "why", "surfaced", "block",
                             "degraded_reason"}


# ── Fail-open content (never 503 on the read path) ─────────────────────────

def test_server_error_degrades_200_never_503(client, monkeypatch):
    import tortoise.hosted_api as ha_mod

    def _boom(*a, **k):
        raise RuntimeError("simulated assembly failure")

    monkeypatch.setattr(ha_mod.TortoiseSDK, "_volunteer_context", _boom)
    r = client.post("/v1/context", json={"window": _window(
        "What did Alice decide?")})
    assert r.status_code == 200, r.text  # fail-open, NEVER 503
    body = r.json()
    assert body["degraded_reason"] == "assembly_error"
    assert body["pointers"] == [] and body["block"] == ""


def test_enforced_slo_breach_degrades_timeout(client, monkeypatch):
    """Induced SLO breach (enforce lane on) → 200 + degraded timeout."""
    import time

    import tortoise.hosted_api as ha_mod
    monkeypatch.setenv("TORTOISE_VOLUNTEER_ENFORCE_SLO", "1")

    orig = ha_mod.TortoiseSDK._volunteer_context

    def _slow(self, window, *a, **k):
        time.sleep(0.4)  # > 300 ms SLO
        return orig(self, window, *a, **k)

    monkeypatch.setattr(ha_mod.TortoiseSDK, "_volunteer_context", _slow)
    r = client.post("/v1/context", json={"window": _window(
        "What did Alice decide?")})
    assert r.status_code == 200
    assert r.json()["degraded_reason"] == "timeout"
    assert r.json()["pointers"] == [] and r.json()["block"] == ""


def test_expired_route_budget_degrades_before_retrieval(client, monkeypatch):
    """When the route's 8xSLO ceiling is already spent before the pipeline
    starts, the worker receives a 0 s deadline and degrades immediately."""
    import concurrent.futures

    import tortoise.hosted_api as ha_mod
    import tortoise.volunteer as volunteer_mod

    # ceiling 0.192 s < the 0.2 s margin, so no budget remains at worker start.
    monkeypatch.setattr(volunteer_mod, "SLO_MS", 24)

    class _InlineWorker:
        def submit(self, fn):
            fut = concurrent.futures.Future()
            try:
                fut.set_result(fn())
            except Exception as exc:
                fut.set_exception(exc)
            return fut

    monkeypatch.setattr(
        ha_mod._monitoring, "daemon_worker", lambda *a, **k: _InlineWorker())
    seen: list[float | None] = []

    def _capture(self, window, *a, **k):
        seen.append(volunteer_mod._remaining_budget_ms())
        return volunteer_mod.degraded_response(volunteer_mod.DEGRADED_TIMEOUT)

    monkeypatch.setattr(ha_mod.TortoiseSDK, "_volunteer_context", _capture)
    r = client.post("/v1/context", json={"window": _window(
        "What did Alice decide?")})
    assert r.status_code == 200
    assert seen == [0.0]
    assert r.json()["degraded_reason"] == "timeout"


def test_hard_ceiling_never_hangs_caller(client, monkeypatch):
    import time

    import tortoise.hosted_api as ha_mod
    import tortoise.volunteer as volunteer_mod
    # Shorten the ceiling (8 × SLO_MS — the route imports SLO_MS from the
    # volunteer module at call time) so the test is fast: 8 × 50 ms.
    monkeypatch.setattr(volunteer_mod, "SLO_MS", 50)

    def _hung(self, window, *a, **k):
        time.sleep(10)

    monkeypatch.setattr(ha_mod.TortoiseSDK, "_volunteer_context", _hung)
    r = client.post("/v1/context", json={"window": _window(
        "What did Alice decide?")})
    assert r.status_code == 200  # never 503, never a hung caller
    assert r.json()["degraded_reason"] == "timeout"


# ── 422 out-of-contract (SDK validates first; HTTP maps the same rules) ────

def test_422_out_of_bounds(client):
    empty = client.post("/v1/context", json={"window": []})
    assert empty.status_code == 422
    huge = client.post("/v1/context", json={
        "window": [{"role": "user", "content": "x"}] * 1001})
    assert huge.status_code == 422
    big = client.post("/v1/context", json={
        "window": [{"role": "user", "content": "y" * 20_000}]})
    assert big.status_code == 422
    bad_budget = client.post("/v1/context", json={
        "window": _window("hi"), "max_pointers": 9})
    assert bad_budget.status_code == 422
    bad_conf = client.post("/v1/context", json={
        "window": _window("hi"), "min_confidence": 1.7})
    assert bad_conf.status_code == 422
    bad_role = client.post("/v1/context", json={
        "window": [{"role": "robot", "content": "hi"}]})
    assert bad_role.status_code == 422


def test_sdk_validates_before_http(client):
    """SDK raises ValueError on the same out-of-contract inputs BEFORE any
    request — the SDK-first contract."""
    sdk = _seed_team_sdk()
    from tortoise.volunteer import VolunteerValidationError
    with pytest.raises(VolunteerValidationError):
        sdk._volunteer_context([])
    with pytest.raises(VolunteerValidationError):
        sdk._volunteer_context(_window("hi"), max_pointers=9)


# ── 429 backoff contract (standard per-key limiter + Retry-After) ──────────

def test_429_rate_limit_retry_after_backoff_safe(monkeypatch, tmp_path):
    """The endpoint rides the shared per-key RateLimitMiddleware: on limit it
    returns 429 + Retry-After (client backoff — not a hard failure).  A
    retry after the window is deterministic (the read path is stateless)."""
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import RateLimitMiddleware
    # #3083: ARM the limiter by stating the value it needs, instead of
    # inheriting whatever the session/ambient shell holds (the middleware
    # reads the flag at CONSTRUCTION time, and `1` is what makes it inert).
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "0")

    mini = __import__("fastapi").FastAPI()
    mini.add_middleware(RateLimitMiddleware, max_per_minute=100,
                        path_limits={"/v1/context": 1})
    # Reuse the real handler (real pipeline + real auth dependency overridden
    # to the no-key lane) — the limiter sees no Bearer → per-IP bucket.
    async def _org():
        return {"org_id": TEST_ORG_ID, "tier": "free", "key_id": None}

    mini.dependency_overrides[get_current_org_gated] = _org
    mini.add_api_route("/v1/context", ha_mod.volunteer_context,
                       methods=["POST"])
    # The per-IP bucket key is derived from the client address
    # (`_bucket_key` → `ip:<host>`), so pin it rather than inheriting the
    # client library's default host name; and the lane keeps the request off
    # the box's ambient graph.
    with (_sdk_lane(os.path.join(str(tmp_path), "limited.db")),
          TestClient(mini, client=("127.0.0.1", 40777)) as tc):
        payload = {"window": _window("What did Alice decide?"),
                   "session_id": "sess_429"}
        first = tc.post("/v1/context", json=payload)
        assert first.status_code == 200, first.text
        # ⛔ The precondition that matters is a HEALTHY first request, not a
        # fast one: `degraded_reason is None` is what goes RED when the
        # read-path warm-up is removed on a box whose cold embedder load
        # exceeds the 2.4 s ceiling. (An elapsed-time bound cannot play this
        # role — the ceiling caps every request well inside the limiter's
        # 60 s window by construction, so such an assertion would be dead
        # weight that reads as a guard.)
        assert first.json()["degraded_reason"] is None, first.json()
        limited = tc.post("/v1/context", json=payload)
        assert limited.status_code == 429, (
            "the limiter did not charge a second request "
            f"(RATE_LIMIT_DISABLED={os.environ.get('RATE_LIMIT_DISABLED')!r}): "
            f"{limited.text}")
        assert "Retry-After" in limited.headers
        # Deterministic read-only: the same request is safe to retry (no
        # state mutated by the 429'd attempt).
        assert tc.get("/health").status_code in (200, 404)


# ── R0: fail-closed auth — 401/403 + zero cross-team (REAL keys) ───────────

class _RealAuthLane:
    """Pin ONE shared DB path BEFORE provision_test_user so the provisioned
    teams' registry rows and the hosted app's lookups land on the same
    redirect-derived server graphs (the test-mode redirect hashes
    session+path+graph_name).  Requests then authenticate through the REAL
    get_current_org path (no auth override — never a mock)."""

    def __init__(self, tmp_path):
        import tortoise.hosted_api as ha_mod
        self.ha_mod = ha_mod
        self.db_path = os.path.join(str(tmp_path), "real.db")
        self._orig = ha_mod.TortoiseSDK.__init__

        def _patched(self_, db_path_arg=None, *, namespace=None,
                     graph_name=None, **kwargs):
            self._orig(self_, self.db_path, namespace=namespace,
                       graph_name=graph_name)

        ha_mod.TortoiseSDK.__init__ = _patched
        os.environ["TORTOISE_DB_PATH"] = self.db_path
        ha_mod._FALLBACK_KEEPALIVE.clear()

    def close(self):
        import os as _os
        self.ha_mod.TortoiseSDK.__init__ = self._orig
        _os.environ.pop("TORTOISE_DB_PATH", None)

    def client(self) -> TestClient:
        return TestClient(app)


@pytest.fixture
def real_auth(tmp_path, monkeypatch):
    from tests._http_fixtures import quiet_boot_sweeps

    lane = _RealAuthLane(tmp_path)
    # The boot retention worker can outlive TestClient and reopen a mirrored
    # Team's graph after provision_test_user has deleted it.
    monkeypatch.setattr(lane.ha_mod, "_run_boot_sweeps", quiet_boot_sweeps)
    yield lane
    lane.close()


def _mint_api_key(real_auth, provisioned: dict) -> str:
    """Mint a REAL APIKey node in the registry control plane the hosted
    auth reads (``namespace="registry"`` — where POST /v1/team/keys writes;
    schema parity: hash_api_key + key_prefix token[:10] + expires_at null).
    The Bearer token authenticates through the REAL get_current_org verify
    path (PBKDF2 + prefix scan + team resolution + suspension check) and the
    per-request _data_sdk(namespace=org_id) tenancy path.

    NOTE (the #2083 external-tenancy fallback, documented): provision_test_user
    scopes its OWN control plane per namespace (``{ns}_control_plane``), which
    the hosted auth layer cannot read by construction — so the key ROW is
    provisioned in the registry plane exactly like the hosted mint paths do,
    bound to the provisioned team id.  The request auth is the real path —
    never a mock, never an auth override."""
    import uuid
    from datetime import UTC, datetime

    from tortoise.auth import hash_api_key
    token = f"tt_{uuid.uuid4().hex}"
    reg = real_auth.ha_mod._make_sdk(namespace="registry")._get_registry()
    reg.query(
        "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
        "key_prefix:$kp, created_by:$cb, created_via:'provisioned', "
        "created_at:$now, expires_at:null})",
        params={"id": f"key-{os.urandom(4).hex()}",
                "tid": provisioned["org_id"],
                "kh": hash_api_key(token), "kp": token[:10],
                "cb": provisioned["user_id"],
                "now": datetime.now(UTC).isoformat()},
    )
    return token


def _plant_team_fact(real_auth, org_id: str, content: str,
                     counter: str | None = None) -> str:
    """Seed a measured belief in the team's data graph via the SAME tenancy
    resolver the endpoint uses (per-request _make_sdk(namespace=org_id))."""
    sdk = real_auth.ha_mod._make_sdk(namespace=org_id)
    claim = sdk._create_point("statement", content)
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.confidence=0.92, "
        "n.posterior_alpha=12.0, n.posterior_beta=1.0",
        params={"id": claim["id"]})
    if counter:
        c = sdk._create_point("statement", counter)
        sdk._create_operator("NAND", c["id"], [claim["id"]])
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.confidence=0.9, "
            "n.posterior_alpha=10.0, n.posterior_beta=1.0",
            params={"id": c["id"]})
    sdk.close()
    return claim["id"]


def test_two_teams_two_keys_zero_cross_team(provision_test_user, real_auth):
    """R0 detection: per-request _make_sdk(namespace=org_id) tenancy — team
    B's key NEVER serves team A's context (0 cross-team), even on
    overlapping entity names (E2E-4 content isolation, not just names)."""
    team_a = provision_test_user(tier="free")
    team_b = provision_test_user(tier="free")
    a_claim = _plant_team_fact(
        real_auth, team_a["org_id"],
        "Harborlight gets a thirty percent allocation from Acme",
        "Harborlight allocation was cut to ten percent by Acme")
    _plant_team_fact(
        real_auth, team_b["org_id"],
        "Harborlight gets a five percent allocation from Beta Corp",
        "Harborlight allocation is under review by Beta Corp")
    key_a = _mint_api_key(real_auth, team_a)
    key_b = _mint_api_key(real_auth, team_b)
    assert key_a != key_b
    auth_a = {"Authorization": f"Bearer {key_a}"}
    auth_b = {"Authorization": f"Bearer {key_b}"}
    client = real_auth.client()
    with client:
        # Team A asks about Acme's Harborlight allocation → sees its own.
        r_a = _context(client, {
            "window": _window("What is Harborlight's allocation from Acme "
                              "right now?"),
            "session_id": "sess_A"}, headers=auth_a)
        assert r_a.status_code == 200, r_a.text
        a_ids = [p["id"] for p in r_a.json()["pointers"]]
        assert a_claim in a_ids, a_ids
        # Team B asks the SAME question about Acme → never A's context.
        r_b = _context(client, {
            "window": _window("What is Harborlight's allocation from Acme "
                              "right now?"),
            "session_id": "sess_B"}, headers=auth_b)
        assert r_b.status_code == 200, r_b.text
        b_ids = [p["id"] for p in r_b.json()["pointers"]]
        # ⛔ The isolation assertion below is `a_claim not in b_ids`, which a
        # DEGRADED read satisfies vacuously (`not in []`). Name the healthy
        # read first, or this test is a false PASS on the one assertion that
        # must never be one.
        assert r_b.json()["degraded_reason"] is None, r_b.json()
        assert a_claim not in b_ids, f"CROSS-TEAM LEAK: {b_ids}"
        # Sanity: B's key resolves B's graph (same window, own content).
        r_b2 = _context(client, {
            "window": _window("What is Harborlight's allocation from Beta "
                              "Corp right now?"),
            "session_id": "sess_B2"}, headers=auth_b)
        assert r_b2.status_code == 200
        assert r_b2.json()["pointers"], "B's own context must resolve"


def test_auth_fail_closed_401_missing_and_invalid(real_auth):
    client = real_auth.client()
    with client:
        missing = client.post("/v1/context", json={
            "window": _window("hi")})
        assert missing.status_code == 401, missing.text
        bad = client.post("/v1/context", json={
            "window": _window("hi")},
            headers={"Authorization": "Bearer tt_garbage_key_0000"})
        assert bad.status_code == 401, bad.text
        wrong_scheme = client.post("/v1/context", json={
            "window": _window("hi")},
            headers={"Authorization": "Basic abc"})
        assert wrong_scheme.status_code == 401


def test_revoked_key_fails_closed(provision_test_user, real_auth):
    team = provision_test_user(tier="free")
    token = _mint_api_key(real_auth, team)
    client = real_auth.client()
    with client:
        ok = client.post("/v1/context", json={
            "window": _window("hi")},
            headers={"Authorization": f"Bearer {token}"})
        assert ok.status_code == 200, ok.text
        # Revoke the key (registry lane: revoked_at is authoritative)…
        from datetime import UTC, datetime
        real_auth.ha_mod._make_sdk(namespace="registry")._get_registry().query(
            "MATCH (k:APIKey {key_prefix:$kp}) SET k.revoked_at=$now",
            params={"kp": token[:10],
                    "now": datetime.now(UTC).isoformat()})
        revoked = client.post("/v1/context", json={
            "window": _window("hi")},
            headers={"Authorization": f"Bearer {token}"})
        # Fail-CLOSED: revoked keys never authenticate (registry lane:
        # 401 invalid-key; Supabase lane: 403 revoked — both fail closed).
        assert revoked.status_code in (401, 403), revoked.text


def test_suspended_team_403(provision_test_user, real_auth):
    team = provision_test_user(tier="free")
    token = _mint_api_key(real_auth, team)
    from datetime import UTC, datetime
    # The suspension check reads the Team node from the REGISTRY control
    # plane (get_current_org's team fetch) — mirror the provisioned team
    # row there (the real signup path creates it) and suspend it.
    reg = real_auth.ha_mod._make_sdk(namespace="registry")._get_registry()
    reg.query(
        "MERGE (t:Team {id:$id}) SET t.suspended_at=$now",
        params={"id": team["org_id"],
                "now": datetime.now(UTC).isoformat()})
    client = real_auth.client()
    with client:
        r = client.post("/v1/context", json={
            "window": _window("hi")},
            headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403, r.text
