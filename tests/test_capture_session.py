# #4282: the tests below were removed with the methods they pin — `test_commit_session_is_not_refused_when_consented`, `test_commit_session_refuses_without_consent_before_extraction`, `test_commit_session_threads_session_date` — which this
# PR deletes outright (see `tortoise/sdk_retired.py`). The surviving capture door is
# driven by the rest of this file under its private name `_capture_session`.
"""SDK capture_session tests (#312 delta 4 + delta 5 speaker tagging, #822).

#822: LLM extraction is the default (and only) capture extraction — the regex
loop was removed as a product path. #3892 (owner ruling 2026-09-18) changed
what a MISSING key means: the capture itself is unconditional — the session's
turns are always STORED (and are keylessly searchable) — and the key gates
ONLY the LLM extraction into memory points (receipt ``extraction_mode``
``"no-provider"``). These tests run against the offline MockModel extractor
(TORTOISE_SESSION_LLM_MOCK=1 seam) so no provider key or network is needed.
"""
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests._provider_env import pin_provider_routing_env, provider_routing_env_names
from tests._verdict import verdict_client
from tortoise import hosted_api as _ha
from tortoise.hosted_api import app, get_current_org
from tortoise.live import _live_only
from tortoise.sdk import TortoiseSDK

# #2242 concurrency test docker-lane guard — mirrors
# tests/test_commit_supersession_parity.py:56-71 (constant + helper only, no
# module-level pytestmark). Single-statement CAS atomicity is server-mode only
# (metering.py doctrine) → the race test skips on URI-less lanes.
_SUPPORTED = {"docker", "redis", "rediss"}


def _detail_text(resp) -> str:
    """The refusal SENTENCE of a capture 409, whichever shape it arrived in.

    #14700 typed BOTH capture `409`s — `{code, message}` — so a bare
    `"disabled" in resp.json()["detail"]` reads the mapping's KEYS and asserts
    nothing about the copy the caller is meant to read (it was False, not an
    error, which is why it had to be found rather than seen). Shape-TOLERANT on
    purpose: a legacy string body must still be readable here, so the assertion
    is about the sentence, not about the envelope.
    """
    detail = resp.json()["detail"]
    if isinstance(detail, dict):
        return str(detail.get("message") or "")
    return str(detail)


def _server_uri_set() -> bool:
    uri = os.environ.get("TORTOISE_DB_URI") or ""
    scheme = uri.split("://", 1)[0]
    return scheme in _SUPPORTED and bool(urlparse(uri).hostname)




# ── #3662: the SDK transmission path requires explicit consent ────────────
# `_post_commit` is the in-repo CLIENT-side transmission primitive for
# session-derived content; #3615's predicate did not reach it, so
# `commit_session` uploaded with no opt-in. The gate now runs twice: first here
# (before any extraction is spent), then at `_post_commit` itself (the
# bypass-proof chokepoint, pinned in tests/test_capture_consent.py).

def _valid_v2_payload() -> dict:
    """A Layer-1 payload the gate ACCEPTS.

    Both tests below need a mocked extraction that would genuinely reach
    `_post_commit`. With an empty ``{}`` (or a payload the Layer-1 gate
    rejects) the SDK appends an error, returns ``ok=False`` BEFORE the POST, and
    the refusal test's ``posted == []`` would hold whether or not the consent
    gate existed — the gate would then be pinned only by ``extracted == []``.

    The shape mirrors ``tests/test_commit_schema.py``'s proven fixture: an
    EMPTY ``client_commit_id`` finalized with the schema's own
    ``compute_client_commit_id``, and a ``provenance_refs`` entry — the gate
    resolves ``source_ref`` against the emitted sources / provenance refs.
    """
    from tortoise.commit_schema import compute_client_commit_id

    raw = {
        "schema_version": "1",
        "session_id": "sess_3662_consent",
        "client_commit_id": "",
        "captured_at": "2026-08-11T10:00:00Z",
        "extractor": {"version": "value@1.0.0", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "consent-gate fixture",
        "story_arc": "",
        "provenance_refs": [{"path": "session.md", "spans": ["0-10"]}],
        "sources": [],
        "entities": [],
        "points": [{
            "id": "pt_" + "3662" * 16,
            "content": "an unconsented transmission must not leave the machine",
            "pointKind": "statement",
            "reason": "NEW",
            "confidence": 0.5,
            "c_cal": 0.5,
            "about_entities": [],
            "source_ref": "session.md",
            "quote": "",
            "status": "live",
        }],
        "operators": [],
        "telemetry": {
            "extractor": {"version": "value@1.0.0", "mode": "byok",
                          "calibration_version": "v3"},
            "model": {"provider": "anthropic", "id": "claude-3-7",
                      "cfg_hash": "h1"},
            "counts": {"kept": 1, "candidate": 1, "segment": 1, "window": 1,
                       "empty_windows": 0},
            "keep_ratio": 1.0,
            "dedup_hits": 0,
            "frontier_calls": 0,
            "llm_cost_usd": 0.0,
            "extraction_ms": 1,
            "retry_count": 0,
            "last_error_code": None,
            "confidence_histogram": [0] * 10,
        },
    }
    raw["client_commit_id"] = compute_client_commit_id(
        raw["session_id"], raw["points"], raw["entities"], raw["operators"],
        raw["summary"], raw["story_arc"], raw.get("events", []),
        raw.get("supersessions", []))
    return raw


def _extract_with_payload(payload: dict, extracted: list):
    """A stand-in for ``extract_session_v2`` that records the call."""
    def _fake(model, conversation, **kw):
        extracted.append(conversation)
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "chain_notes": [], "link_before_create": [],
                "warnings": [], "story_arc": "", "search": {},
                "stats": {}, "errors": []}
    return _fake






def test_capture_session_module_isolates_real_home(tmp_path):
    """#3662 review (P2): pin the HOME isolation the module-wide fixture gives.

    ⚠️ The fixture's ORIGINAL justification is gone: it existed because
    ``test_commit_session_refuses_without_consent_before_extraction`` drove
    ``record_capture_declined()``, which CREATED
    ``$HOME/.tortoise/capture-consent-notice`` — and `#4282` retired that test
    with the public ``commit_session`` door. What survives is the READ side:
    ``_post_commit`` refuses through ``capture_consent.capture_declined_reason()``
    (pinned by ``test_capture_consent.py::test_sdk_post_commit_refuses_without_consent_and_never_posts``),
    and that resolution reads ``Path.home()`` on the very path this module
    drives 120+ times. The isolation therefore stays — it is what keeps a
    future consent-declining test HERE from resolving the developer's real
    ``$HOME`` — but it is pinned on the RESOLUTION it still guarantees, not on
    a writer this file no longer has. Assert the resolved location, not the
    notice text.
    """
    from tortoise.capture_consent import capture_notice_path

    assert os.environ.get("HOME") == str(tmp_path), (
        "tests/test_capture_session.py must isolate HOME (see _isolated_home)")
    assert capture_notice_path() == tmp_path / ".tortoise" / (
        "capture-consent-notice")


def test_the_isolated_home_does_not_isolate_the_model_cache(tmp_path):
    """#10010: the HOME isolation above must not take the MODEL cache with it.

    ``huggingface_hub`` reads ``HF_HOME`` (default ``~/.cache/huggingface``) at
    IMPORT time, and ``sentence_transformers`` is imported lazily — inside the
    first test that needs an embedding. With only ``HOME`` redirected, that
    first import freezes the cache inside a per-test tmp dir, so the load finds
    an EMPTY cache and pays the cold path instead of using the copy CI
    provisioned (``Cache HF embedding model`` + ``Embedding model REQUIRED``).

    Measured on test-slow (e) at 2feca037f (run 41183376264): 120 of 857 items
    in 2405 s, watchdog-killed with zero failures — a red check no failure
    identity could explain. Pinned here because the isolation lives HERE; its
    counterpart that keeps the cache outside it is ``tests/conftest.py``'s
    ``HF_HOME`` pin, assigned at conftest import (too late for a per-test flag,
    per the vendor's own "read at import time" contract).
    """
    hf_home = os.environ.get("HF_HOME")
    assert hf_home, (
        "the suite must pin HF_HOME at conftest import (tests/conftest.py) — a "
        "lazily imported huggingface_hub would otherwise freeze the model "
        "cache inside this test's redirected $HOME and every load pays cold")
    cache = Path(hf_home)
    assert cache.is_absolute(), f"HF_HOME must be absolute, got {cache}"
    # The exact shape the leak took: `~/.cache/huggingface` re-resolved under
    # the isolated HOME.
    assert cache != Path(os.environ["HOME"]) / ".cache" / "huggingface", (
        "HF_HOME resolves under the isolated $HOME — the model cache is "
        "per-test again, which is what made the leg cold-load per test")
    assert Path(tmp_path) not in cache.parents and cache != Path(tmp_path), (
        f"HF_HOME ({cache}) must not live in the per-test tmp dir")


def test_the_pinned_cache_is_the_one_huggingface_hub_froze():
    """#10010: the pin must land BEFORE the vendor constants freeze.

    ``huggingface_hub`` documents that its environment is read at import time and
    "any modification made afterwards will not be taken into account", so an
    ``HF_HOME`` set per-test would be inert. This asserts the constant the loader
    actually uses is the pinned one — the difference between a pin and a wish.

    ``importorskip``, not a bare import (#10010 review F5): ``huggingface_hub``
    arrives only through the ``embeddings`` extra, plain ``uv sync`` is a
    documented supported state (``AGENTS.md`` → *"Plain ``uv sync`` (no extras)
    yields a KEYWORD-ONLY product"*), and this file imports nothing
    embedder-related at module level so it otherwise runs there. In a bare dev
    env this must SKIP, not ERROR — the rule this repo already wrote down for
    this package in ``tests/test_sdk_group3.py`` (#880).
    """
    pytest.importorskip("huggingface_hub")
    from huggingface_hub import constants

    hf_home = Path(os.environ["HF_HOME"])
    assert Path(constants.HF_HOME) == hf_home, (
        f"huggingface_hub froze HF_HOME={constants.HF_HOME}, not the pinned "
        f"{hf_home} — the pin happened after the import, so it is inert")
    assert Path(constants.HF_HUB_CACHE) == hf_home / "hub", (
        f"the hub cache ({constants.HF_HUB_CACHE}) is not under the pinned "
        f"HF_HOME ({hf_home})")


def test_the_default_hf_home_is_the_one_the_vendor_would_resolve(tmp_path):
    """#10010 review F4: the pin must name the cache the VENDOR would pick.

    The pin's own justification used to be "identical value" to the vendor's
    default, but it hardcoded the no-XDG arm: `huggingface_hub` resolves
    ``$XDG_CACHE_HOME/huggingface`` when that variable is set, so on any such
    host the pin REDIRECTED the suite away from the cache the loader would have
    used — silently, because ``test_the_pinned_cache_is_the_one_huggingface_hub_
    froze`` only compares the pinned env value to the frozen constant, which is
    equal by construction once the pin has landed.

    Discriminating, not self-referential: the vendor's OWN constant is built in
    a subprocess from the same environment, for both arms of the fallback, and
    the pin's helper must agree with it. The old hardcoded
    ``~/.cache/huggingface`` disagrees on the XDG arm — which is what this test
    would have caught.
    """
    import subprocess
    import sys

    from tests.conftest import _default_hf_home

    base = {k: v for k, v in os.environ.items() if k not in ("HF_HOME", "XDG_CACHE_HOME")}
    xdg = str(tmp_path / "xdg")

    for label, extra in (("XDG unset", {}), ("XDG set", {"XDG_CACHE_HOME": xdg})):
        env = {**base, **extra}
        probe = subprocess.run(
            [sys.executable, "-c",
             "from huggingface_hub import constants; print(constants.HF_HOME)"],
            env=env, capture_output=True, text=True, timeout=300)
        if probe.returncode != 0:
            pytest.skip(f"huggingface_hub not importable in this env: {probe.stderr[-300:]}")
        vendor = probe.stdout.strip()
        ours = _default_hf_home(extra)
        assert ours == vendor, (
            f"[{label}] the HF_HOME pin resolves to {ours!r} but "
            f"huggingface_hub resolves {vendor!r} from the same environment — "
            f"the pin must name the cache the loader would use, or the suite "
            f"cold-loads on every test")

    # The XDG arm is not decorative: it moves the answer.
    assert _default_hf_home({"XDG_CACHE_HOME": xdg}) == str(Path(xdg) / "huggingface")


# Legacy predicate name for negative-direction tests (#281). Kept as a
# constant so no edge-syntax literal appears in source (Task 5 sweep requires
# zero hits) — same pattern as tests/test_ranking.py.
_LEGACY_INSTANTIATES = "INSTANTIATES"


@pytest.fixture(autouse=True)
def llm_extraction_provider(monkeypatch):
    """Install the offline MockModel session extractor (#822) — the M2 LLM
    pipeline runs with zero network regardless of ambient provider keys
    (the dev shell has real OPENROUTER/DEEPSEEK keys). Any test that needs
    the keyless path clears the seam AND the provider keys itself."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


@pytest.fixture(autouse=True)
def _pinned_provider_routing_env(monkeypatch):
    """#3699: remove the AMBIENT provider-routing env for every test in this
    module, from the canonical registries (`tests/_provider_env.py`).

    The per-test ``monkeypatch.delenv`` lists are hand-lists and had drifted
    from the gates: an ambient ``TORTOISE_EXTRACTOR_PROVIDER=openrouter`` or
    ``VENICE_API_KEY`` decided the five #1530 gate/failover tests above,
    turning the developer's shell into the test result. Clearing the derived
    name set HERE means a routing test's outcome is set by the test's own
    environment — a test that needs a provider still sets one explicitly, and
    its ``monkeypatch`` write wins over this teardown-undone removal.

    ``TORTOISE_SESSION_LLM_MOCK`` is NOT in the set (see the module docstring):
    the sibling ``llm_extraction_provider`` fixture above owns that seam.
    """
    pin_provider_routing_env(monkeypatch)


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    """#3662 review (P2): never let this module resolve the developer's real
    ``$HOME``.

    ⚠️ Restated after `#4282` (the wording below used to name a test that PR
    deleted): the fixture was added because an unconsented-refusal test drove
    ``capture_consent.capture_declined_reason()`` → ``record_capture_declined()``,
    which resolves ``Path.home()/.tortoise/capture-consent-notice`` and CREATES
    it — so a normal pytest run left the durable #3615 migration notice in the
    real ``$HOME``, and the next interactive ``tortoise`` command printed it.
    That test went with the public ``commit_session`` door, so nothing here
    writes the notice any more; the fixture is kept because the consent READ
    still resolves ``Path.home()`` on the path this module drives, and pinning
    it costs nothing. Mirrors ``test_capture_consent.py::_isolated`` for the HOME half only: the
    suite-wide ``_capture_consent_default_on`` grant stays in force here (unlike
    that file's decline matrix), so the consented control test is unaffected.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    # #10010: the MODEL cache is deliberately NOT isolated with it — `HF_HOME` is
    # pinned to the pre-isolation cache root at conftest import (see
    # `test_the_isolated_home_does_not_isolate_the_model_cache` for why: the
    # lazily imported huggingface_hub froze this cache inside this per-test tmp
    # dir and every load paid the cold path).


@pytest.fixture()
def sdk(tmp_path):
    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


CONV = [
    {"role": "user", "content": "I think the auth dead-end is the top issue. "
                                "We decided to ship serve --http first."},
    {"role": "assistant", "content": "Agreed. Evidence suggests the website "
                                     "config is the root cause."},
    {"role": "user", "content": "ok"},
]


def test_capture_session_shape(sdk):
    res = sdk._capture_session(CONV)
    assert res["session_id"].startswith("session_")
    assert res["turns"] == 3
    assert res["extracted"] >= 1
    assert all(p["kind"] in ("decision", "statement") for p in res["points"])
    # #822/#1530: extraction_mode reports what actually ran — the v2 LLM
    # extractor via the mock seam reports the resolved route ("llm:mock").
    assert res["extraction_mode"] == "llm:mock"
    assert res["extraction_provider"] == "mock"
    # P1 #1529: success responses carry the fail-closed surface — ok=True, no
    # errors. warnings is an ADDITIVE surface: E3 (#1535) now emits a source-
    # turn resolution warning on the offline mock path (the mock's embed point
    # has no source_turn_id/quote match) — the response carries it, never
    # crashes on it (assert list-ness, not emptiness).
    assert res["ok"] is True
    assert res["errors"] == []
    assert isinstance(res["warnings"], list)


def test_capture_v2_persists_passthrough_props_on_node(sdk, monkeypatch):
    """#2813: the four E3 fields the v2 extractor emits (quote / when /
    search_keys / source_turn_id) must land as NODE properties — not merely
    ride the capture response's ``props`` superset. The extractor is shared
    with the eval lane (tools/longmem_eval/ingest_v2.py), whose writer DID
    persist them; the SDK persistence writer was forked and silently dropped
    them, so the reply looked correct while the node stored nothing."""
    import tortoise.extractor_v2 as ev2

    payload = {
        "entities": [],
        "events": [],
        "points": [{
            "id": "pt_2813_regression",
            "content": "the auth dead-end is the top issue",
            "pointKind": "statement",
            "reason": "NEW",
            "confidence": 0.5,
            "c_cal": 0.5,
            "about_entities": [],
            "source_ref": "session.md",
            "quote": "We decided to ship serve --http first.",
            "status": "draft",
            "search_keys": ["auth", "dead-end"],
            "source_turn_id": "turn-2813",
            "when": "2026-08-01",
        }],
        "operators": [],
    }

    def _fake_extract(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "chain_notes": [], "link_before_create": [],
                "warnings": [], "story_arc": "", "search": {},
                "stats": {}, "errors": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert len(res["points"]) == 1, res["points"]
    pid = res["points"][0]["id"]
    # Response shape is deliberately UNCHANGED: the passthrough whitelist
    # still reports the raw payload values (search_keys stays a list there).
    assert res["points"][0]["props"] == {
        "quote": "We decided to ship serve --http first.",
        "when": "2026-08-01",
        "search_keys": ["auth", "dead-end"],
        "source_turn_id": "turn-2813",
    }
    # The actual regression: the NODE carries them (search_keys flattened to
    # the graph's space-joined string by _flatten_search_keys_prop).
    row = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) "
        "RETURN n.quote, n.when, n.search_keys, n.source_turn_id",
        params={"id": pid},
    ).result_set[0]
    assert row[0] == "We decided to ship serve --http first.", row
    assert row[1] == "2026-08-01", row
    assert row[2] == "auth dead-end", row
    assert row[3] == "turn-2813", row


def _money_payload(content: str, *, quote: str = "",
                   pid: str = "pt_2817_money") -> dict:
    """One v2 payload point carrying ``content``; ``quote`` is the E3 excerpt."""
    return {
        "entities": [],
        "events": [],
        "points": [{
            "id": pid,
            "content": content,
            "pointKind": "statement",
            "reason": "NEW",
            "confidence": 0.5,
            "c_cal": 0.5,
            "about_entities": [],
            "source_ref": "session.md",
            "quote": quote,
            "status": "draft",
        }],
        "operators": [],
    }


def _read_money_row(sdk, pid: str) -> list:
    # #11827: `asOf` is retired — a value carries no temporal slot of its own,
    # so the value columns are the FOUR shape fields and the instant is read off
    # the carrier (`validFrom`) by `_read_point_date` below.
    return list(sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) "
        "RETURN n.amountMinor, n.currency, n.minorUnitExponent, n.verbatim",
        params={"id": pid},
    ).result_set[0])


def _read_point_date(sdk, pid: str):
    """The node's stored `validFrom` — the carrier's valid-time start."""
    return sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.validFrom",
        params={"id": pid},
    ).result_set[0][0]


def test_capture_derives_the_money_value_onto_the_node(sdk, monkeypatch):
    """#2817 (route 2): the S5 derivation must reach the GRAPH, not just exist.

    The derive half landed in ``tortoise/value_normalizer.py`` (#9004) and the
    Point lane DECLARES the five money keys (#8976), but the capture seam
    filtered the point dict down to ``_CAPTURE_PASSTHROUGH_PROPS`` — which the
    money keys are not in and must not be in — so a typed amount reached no
    node at all. RED before the fix: ``n.amountMinor`` is ``None`` (the
    KeyError-free form of "the value was dropped").

    The response shape is deliberately unchanged: a money value is a graph
    structural field read back with ``money.read_money_value`` (design §7.1 —
    server-written, never a client field), so it is not advertised on the
    capture receipt.
    """
    _install_fake_extract(monkeypatch, _money_payload(
        "The tranche released EUR 800 last week.",
        quote="the tranche released EUR 800"))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    pid = res["points"][0]["id"]
    amount, currency, exponent, verbatim = _read_money_row(sdk, pid)
    assert amount == 80_000, (amount, currency, exponent, verbatim)
    assert currency == "EUR"
    assert exponent == 2
    assert verbatim == "800"
    # #11827: no asserted date in the claim, so no invented start either — the
    # carrier's absent-start rule (§4.7), never a fabricated `now`.
    assert _read_point_date(sdk, pid) is None
    assert verbatim in "The tranche released EUR 800 last week."
    # No response widening: the receipt still describes only the passthrough
    # subset, so a create (stores, does not advertise) and a dedup hit (writes
    # nothing) stay symmetric.
    assert "amountMinor" not in res["points"][0]["props"], res["points"][0]


def test_capture_derives_money_from_content_not_the_200_char_quote(
        sdk, monkeypatch):
    """The derivation source is the stored CLAIM, never the ``quote`` excerpt.

    ``quote`` is cut at 200 chars in the extractor. A value straddling that cut
    types the truncated PREFIX — and the resulting ``verbatim`` is still a
    byte-exact substring, so the §6/T1 traceability check would PASS on a wrong
    reading (the 1000x-class defect this issue exists to prevent, reintroduced
    by truncation).

    Two arms, both RED if a lane ever switches the source to ``quote``:
      * a money value past char 200 of a long claim still types correctly;
      * a money value present ONLY in ``quote`` types nothing.
    """
    filler = "the pilot ran and the notes stayed inconclusive " * 6
    long_content = f"{filler}and then the tranche released EUR 800"
    assert len(long_content) > 200
    assert long_content.index("EUR 800") > 200

    _install_fake_extract(monkeypatch, _money_payload(
        long_content, quote=long_content[:200]))
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    amount = _read_money_row(sdk, res["points"][0]["id"])[0]
    assert amount == 80_000, amount

    # ...and the quote is NOT a source: money in the excerpt alone types nothing.
    _install_fake_extract(monkeypatch, _money_payload(
        "the pilot phase stayed inconclusive", quote="EUR 800 released",
        pid="pt_2817_quote_only"))
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert _read_money_row(sdk, res["points"][0]["id"])[0] is None, res["points"]


def test_capture_feeds_the_asserted_date_into_valid_from(sdk, monkeypatch):
    """#11827 step 1, end to end: the asserted date becomes `validFrom`.

    Measured BEFORE the change (`asOf` only, no `when`): the node's only date
    was `asOf`, which the temporal read path never looks at, so a value
    asserted on 2026-03-31 read as TRUE AT 2020-01-01 (an absent `validFrom` is
    an open start). AFTER: the derivation is lifted out of the money path and
    the seam writes it as the carrier's valid-time start, so the historical
    read answers absent before the instant and found on/after it.
    """
    _install_fake_extract(monkeypatch, _money_payload(
        "as of 2026-03-31, the tranche stood at EUR 800 committed",
        pid="pt_11827_asof"))
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    pid = res["points"][0]["id"]

    # the date is on the CARRIER, and NOT on the value
    assert _read_point_date(sdk, pid) == "2026-03-31"
    node = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.asOf", params={"id": pid},
    ).result_set[0][0]
    assert node is None, "a value must carry no temporal slot of its own"

    # the read path now answers from the data instead of from an open start
    for instant, expected in (("2020-01-01", "absent"),
                              ("2026-03-30", "absent"),
                              ("2026-03-31", "found")):
        got = sdk.get_historical_knowledge(pid, instant)
        assert got["status"] == expected, (instant, got.get("status"))


def test_a_model_when_is_never_overridden_by_the_derived_date(
        sdk, monkeypatch):
    """The derivation is a FALLBACK, not an override.

    `when` is model-judged and names the occurrence time; the derivation is a
    deterministic reading of the same sentence. When the model supplies one, it
    wins — otherwise a claim about "on 2026-03-31 we committed X, effective
    from Q3" would have its occurrence time silently replaced.
    """
    payload = _money_payload(
        "as of 2026-03-31, the tranche stood at EUR 800 committed",
        pid="pt_11827_model_when")
    payload["points"][0]["when"] = "2026-03-15"
    _install_fake_extract(monkeypatch, payload)
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert _read_point_date(sdk, res["points"][0]["id"]) == "2026-03-15"


def test_a_claim_naming_no_instant_invents_no_start(sdk, monkeypatch):
    """§4.7's absent-start rule, stated in the approved clause: where a value
    names no instant, the carrier records NO start — the write path reports it
    rather than inventing one. No `now`, no clock, no borrow."""
    _install_fake_extract(monkeypatch, _money_payload(
        "the tranche released EUR 800 last week", pid="pt_11827_undated"))
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert _read_point_date(sdk, res["points"][0]["id"]) is None
    # …and REPORTS it (§4.7's own clause: "the write path reports it rather than
    # inventing one"). The value is stored — a claim must not sink for want of a
    # date — and the receipt says the start is absent, so "no start" is never
    # indistinguishable from "nobody looked".
    assert any("no validFrom recorded" in w for w in res["warnings"]), res[
        "warnings"]


def test_capture_keeps_the_claim_when_the_derived_amount_is_unstorable(
        sdk, monkeypatch):
    """#2817 (review P1): a DERIVED value must never sink the record it came
    from. An ``amountMinor`` above the store's INT64 domain is refused by
    ``_sanitize_props`` (#4647), and before this fix that refusal cost the
    whole POINT — the claim was never written and the capture reported
    `ok=False` (a partially-written session reported as failed).

    The value is now refused at the Layer-1 boundary (``money.py``), so the
    normalizer abstains, the point is written with its prose intact, and the
    abstention is VISIBLE on the receipt — never a silent guess, never a lost
    claim.
    """
    content = "The facility size was EUR 123456789012345678 for the year."
    _install_fake_extract(monkeypatch, _money_payload(content))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert res["extracted"] == 1, res
    pid = res["points"][0]["id"]
    assert _read_money_row(sdk, pid)[0] is None, _read_money_row(sdk, pid)
    stored_content = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.content", params={"id": pid},
    ).result_set[0][0]
    assert stored_content == content
    assert any("refused_by_layer1" in w for w in res["warnings"]), res[
        "warnings"]


def test_capture_never_types_an_ambiguous_amount(sdk, monkeypatch):
    """The seam inherits the design's abstention (Option A, #2817):
    ``R$ 1.234,56`` is NOT typed at all — never as ``1.234`` — and the raw
    prose stays exactly as the extractor wrote it (prose is load-bearing)."""
    _install_fake_extract(monkeypatch, _money_payload(
        "R$ 1.234,56 was committed to the tranche."))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    pid = res["points"][0]["id"]
    assert _read_money_row(sdk, pid)[0] is None, _read_money_row(sdk, pid)
    stored_content = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.content", params={"id": pid},
    ).result_set[0][0]
    assert stored_content == "R$ 1.234,56 was committed to the tranche."


# ── #2817 review F1/F2: the money abstention CHANNEL at the capture seam ───
#: A point whose claim carries a bare number and no currency anchor. Every one
#: of these drops as ``no_currency_anchor`` — the design's named abstention
#: (§6/T3) — which the seam MUST report.
_UNANCHORED_CLAIMS = (
    "the tranche released 800 last week",
    "the policy covers all 800 accounts",
    "800 people were hired",
)


def _money_channel(*contents: str) -> dict:
    """The v2 payload for ``contents`` — one point per claim."""
    return {
        "entities": [],
        "events": [],
        "points": [{
            "id": f"pt_2817_f1_{i}",
            "content": content,
            "pointKind": "statement",
            "reason": "NEW",
            "confidence": 0.5,
            "c_cal": 0.5,
            "about_entities": [],
            "source_ref": "session.md",
            "quote": content[:200],
            "status": "draft",
        } for i, content in enumerate(contents)],
        "operators": [],
    }


def _money_warnings(res: dict) -> list[str]:
    return [w for w in res.get("warnings") or []
            if "value-normalizer" in w]


def test_a_money_derivation_failure_stays_point_local(sdk, monkeypatch):
    """#2817 review F1 (P3): the derivation sits inside the per-point guard.

    The abstention path is the ONE conversion that keeps a store-refused amount
    from raising into the capture loop (``value_normalizer``'s
    ``except MoneyValueError``), and the seam must not be able to undo that: the
    derive call has to sit INSIDE the loop's ``try``, so a raise costs the point
    it belongs to and nothing else. Above the ``try`` it would escape the whole
    points loop after the Session and its turns were already written — no
    receipt, no ``errors`` entry, the partial-write shape #2817 removed.

    RED with the call above the ``try``: the exception propagates out of
    ``capture_session`` and the healthy sibling point is never written.
    """
    import tortoise.sdk as _sdk_module

    real = _sdk_module.normalize_money_props

    def _boom(text, **kwargs):
        if "explode" in text:
            raise ValueError("derivation exploded")
        return real(text, **kwargs)

    monkeypatch.setattr(_sdk_module, "normalize_money_props", _boom)
    _install_fake_extract(monkeypatch, _money_channel(
        "the tranche released EUR 800 last week",
        "the explode claim reached the seam"))

    res = sdk._capture_session(CONV)          # must NOT raise
    written = [p["text"] for p in res["points"]]
    assert written == ["the tranche released EUR 800 last week"], res["points"]
    assert any("derivation exploded" in e for e in res["errors"]), res["errors"]


def test_capture_reports_money_abstentions_once_per_capture(sdk, monkeypatch):
    """#2817 review F1: ONE bounded summary entry, never one line per point.

    Three claims each carrying a bare number used to append three separate
    ``value-normalizer: no typed money value (...)`` lines, so the capture
    receipt's length was a function of how many points happened to mention a
    number. It is now one aggregated entry carrying the TRUE count — bounded
    structurally (one entry per capture, at most one bucket per closed-set
    reason), which is the #5654 shape used by the supersession channel in the
    same function.

    RED before the fix: three entries, none of them carrying the total.
    """
    _install_fake_extract(monkeypatch,
                          _money_channel(*_UNANCHORED_CLAIMS))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert res["extracted"] == 3, res
    channel = _money_warnings(res)
    assert len(channel) == 1, channel
    assert "3 point(s)" in channel[0], channel
    assert "no_currency_anchor \u00d73" in channel[0], channel


def test_capture_keeps_the_named_abstention_reportable_through_the_seam(
        sdk, monkeypatch):
    """#2817 review F2: the seam's ``warn_on`` is pinned FROM THE RECEIPT.

    If the seam passed ``warn_on=frozenset()`` — silencing §6/T3's named
    abstention, the one reason the design requires be reported — no test would
    go red. This one does: ``no_currency_anchor`` must reach ``res["warnings"]``
    for a claim that carries a number it could not type.
    """
    _install_fake_extract(monkeypatch, _money_payload(
        "1.234,56 last quarter"))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    channel = _money_warnings(res)
    assert len(channel) == 1, channel
    assert "no_currency_anchor" in channel[0], channel


def test_capture_says_nothing_about_a_claim_with_no_number(
        sdk, monkeypatch):
    """The OTHER direction of the same pin (#2817 review F1/F2): ``no_candidate``
    is suppressed at the seam, because it fires on every numberless sentence
    and would drown a receipt that was previously ``warnings: []``.

    Drives a claim with no digit at all: if the seam ever passed
    ``warn_on=None`` (report every reason), this reds.
    """
    _install_fake_extract(monkeypatch, _money_payload(
        "we plan to hire engineers and revisit the plan"))

    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert _money_warnings(res) == [], res.get("warnings")


def test_capture_money_receipt_is_the_same_on_a_dedup_hit(sdk, monkeypatch):
    """#2817 review F1: the receipt is not a function of GRAPH STATE.

    The derivation used to sit inside the create branch, so the first session
    to carry a claim warned and the second (a content-hash hit on the same
    content) did not — for byte-identical content. The abstention is now
    counted on every payload point, so both receipts are identical.

    RED before the fix: ``[]`` (or nothing) on the second capture.
    """
    content = _UNANCHORED_CLAIMS[0]
    _install_fake_extract(monkeypatch, _money_payload(content))

    first = sdk._capture_session(CONV)
    assert first["ok"] is True, first
    assert first["points"][0]["dedup"] == "new", first["points"]

    second = sdk._capture_session(CONV)
    assert second["ok"] is True, second
    # The second capture resolved to the existing canonical — no prop writes.
    assert second["points"][0]["dedup"] == "content_hash_hit", second["points"]
    assert second["points"][0]["id"] == first["points"][0]["id"], (
        first["points"], second["points"])

    assert _money_warnings(first), first.get("warnings")
    assert _money_warnings(second) == _money_warnings(first), (
        first.get("warnings"), second.get("warnings"))


def _passthrough_payload(content: str) -> dict:
    """The v2 payload shape the #2813/#2949 tests drive — one point carrying
    all four E3 passthrough fields."""
    return {
        "entities": [],
        "events": [],
        "points": [{
            "id": "pt_2949_passthrough",
            "content": content,
            "pointKind": "statement",
            "reason": "NEW",
            "confidence": 0.5,
            "c_cal": 0.5,
            "about_entities": [],
            "source_ref": "session.md",
            "quote": "We decided to ship serve --http first.",
            "status": "draft",
            "search_keys": ["auth", "dead-end"],
            "source_turn_id": "turn-2813",
            "when": "2026-08-01",
        }],
        "operators": [],
    }


def _install_fake_extract(monkeypatch, payload: dict) -> None:
    import tortoise.extractor_v2 as ev2

    def _fake_extract(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "chain_notes": [], "link_before_create": [],
                "warnings": [], "story_arc": "", "search": {},
                "stats": {}, "errors": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)


def _read_passthrough_props(sdk, pid: str) -> list:
    return list(sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) "
        "RETURN n.quote, n.when, n.search_keys, n.source_turn_id",
        params={"id": pid},
    ).result_set[0])


def test_capture_dedup_hit_reports_stored_props_not_payload(sdk, monkeypatch):
    """#2949 (review P2): the v2 seam's dedup step-2 pre-resolves the canonical
    BEFORE calling create_point, so a dedup hit writes none of the four
    passthrough props — yet the response used to append the payload's ``props``
    dict. The response thus
    advertised quote/when/search_keys/source_turn_id that were ABSENT from the
    resolved node: the exact #2813 symptom ("the reply looked correct while the
    node stored nothing") persisting on the dedup path. A canonical written
    before #2813 — or by a lane that does not pass these fields — carries none
    of them, so the seam must report the STORED state (the same principle as
    step 2's "never report a phantom id").

    MUTATION THAT REDS THIS TEST: remove the read-back
    (``if not created_here:`` → ``if False:``) — the response then echoes the
    payload and advertises props the node does not have. An UNCONDITIONAL
    read-back (``→ if True:``) does NOT red this test — it still yields the
    canonical's empty stored props here; it reds the create-path
    ``test_capture_v2_persists_passthrough_props_on_node`` instead."""
    content = "the auth dead-end is the top issue"
    # Pre-existing canonical with NO passthrough props (pre-#2813 shape).
    canonical = sdk._create_point("statement", content)
    assert _read_passthrough_props(sdk, canonical["id"]) == \
        [None, None, None, None]

    _install_fake_extract(monkeypatch, _passthrough_payload(content))
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert len(res["points"]) == 1, res["points"]
    # Resolved to the PRE-EXISTING canonical, no new node minted.
    assert res["points"][0]["id"] == canonical["id"], res["points"]
    assert res["points"][0]["dedup"] == "content_hash_hit", res["points"]

    # THE PARITY: the response must not advertise props the node lacks.
    assert res["points"][0]["props"] == {}, res["points"][0]["props"]
    assert _read_passthrough_props(sdk, canonical["id"]) == \
        [None, None, None, None]


def test_capture_dedup_hit_reports_stored_values_over_payload(
        sdk, monkeypatch):
    """#2949 (review P2), second arm: when the canonical DOES carry stored
    passthrough props, the dedup-hit response must report THOSE (read back,
    never re-stamped) — not the payload's. Guards the vacuous alternative fix
    of blanking ``props`` on every dedup hit: the stored state must survive.
    ``search_keys`` is reported in its stored flat-string form
    (``_flatten_search_keys_prop``)."""
    content = "the auth dead-end is the top issue"
    canonical = sdk._create_point(
        "statement", content, quote="ORIGINAL quote", when="2020-01-01",
        search_keys=["original", "keys"], source_turn_id="turn-0")

    _install_fake_extract(monkeypatch, _passthrough_payload(content))
    res = sdk._capture_session(CONV)
    assert res["points"][0]["id"] == canonical["id"], res["points"]
    assert res["points"][0]["props"] == {
        "quote": "ORIGINAL quote",
        "when": "2020-01-01",
        "search_keys": "original keys",
        "source_turn_id": "turn-0",
    }, res["points"][0]["props"]
    # The canonical was never re-stamped (first-writer).
    assert _read_passthrough_props(sdk, canonical["id"]) == [
        "ORIGINAL quote", "2020-01-01", "original keys", "turn-0"]


def test_capture_create_path_omits_unstored_passthrough_props(
        sdk, monkeypatch):
    """#2949 (re-review P2): the CREATE path must mirror the graph's PRESENCE,
    not the payload's. Two payload props are never stored on the node:
      - ``search_keys: []`` — the v2 extractor emits the list unconditionally
        (``_clean_search_keys(None) -> []``) and create_point's
        ``_flatten_search_keys_prop`` POPS an empty/blank list;
      - ``source_turn_id: None`` — emitted unconditionally as ``int|None``
        and never persisted (the graph drops null props).
    Both must be omitted from the response; a field the node DOES hold stays
    advertised.

    MUTATION THAT REDS THIS TEST: delete the presence normalization above the
    write (the ``if v is not None`` filter and/or the empty-search_keys pop) —
    the response again advertises a field the node does not hold."""
    content = "the auth dead-end is the top issue"
    payload = _passthrough_payload(content)
    payload["points"][0]["search_keys"] = []
    payload["points"][0]["source_turn_id"] = None

    _install_fake_extract(monkeypatch, payload)
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert len(res["points"]) == 1, res["points"]
    pid = res["points"][0]["id"]
    quote, when, sk, tid = _read_passthrough_props(sdk, pid)
    assert sk is None, (quote, when, sk, tid)   # popped by _flatten_search_keys_prop
    assert tid is None, (quote, when, sk, tid)  # a null prop is not stored
    # ...so the response advertises neither.
    assert "search_keys" not in res["points"][0]["props"], res["points"]
    assert "source_turn_id" not in res["points"][0]["props"], res["points"]
    # The fields the node DOES hold stay advertised.
    assert res["points"][0]["props"] == {
        "quote": "We decided to ship serve --http first.",
        "when": "2026-08-01",
    }, res["points"][0]["props"]


def test_capture_passthrough_read_clause_covers_whitelist():
    """#2949 (review F4): the dedup-hit read-back field list is DERIVED from
    the single ordered declaration, so it cannot silently omit a newly
    whitelisted E3 field — the pre-fix defect, where the create path stored by
    whitelist membership while a hand-written inline RETURN omitted the field
    (the #2813 class on the dedup path).

    MUTATION THAT REDS THIS TEST: hand-write the read-back (drop a field from
    ``_capture_passthrough_read_fields``) — the coverage assertion fails."""
    from tortoise.sdk import (
        _CAPTURE_PASSTHROUGH_ORDER,
        _CAPTURE_PASSTHROUGH_PROPS,
        _capture_passthrough_read_fields,
    )
    clause = _capture_passthrough_read_fields()
    missing = sorted(
        k for k in _CAPTURE_PASSTHROUGH_PROPS if f"n.{k}" not in clause)
    assert missing == [], (
        f"read-back {clause!r} omits whitelisted props {missing!r}")
    assert clause.count("n.") == len(_CAPTURE_PASSTHROUGH_PROPS), clause
    assert set(_CAPTURE_PASSTHROUGH_ORDER) == set(_CAPTURE_PASSTHROUGH_PROPS)
    assert len(_CAPTURE_PASSTHROUGH_ORDER) == len(_CAPTURE_PASSTHROUGH_PROPS)


def test_capture_passthrough_read_helper_reads_every_whitelisted_prop(sdk):
    """#2949 (review F4) behavioral arm: the shared read-back helper returns
    EVERY whitelisted field the node holds, through the SAME generated RETURN
    clause. A runtime drop (a field missing from the derivation) REDs here.
    ``search_keys`` is read back in its stored flat-string form."""
    from tortoise.sdk import _CAPTURE_PASSTHROUGH_PROPS
    # #5007: the probe writes EVERY whitelisted field, so the "node holds"
    # set stays equal to the whitelist — a newly whitelisted OPTIONAL field
    # (span_start/span_end are absent on a spanless point) would otherwise
    # make this assertion vacuous rather than red.
    pid = sdk._create_point(
        "statement", "read helper probe", quote="q-2949",
        when="2026-01-01", search_keys=["a", "b"],
        source_turn_id="turn-2949",
        span_start=0, span_end=5)["id"]
    stored = sdk._read_capture_passthrough_props(sdk._get_proj(), pid)
    assert set(stored) == set(_CAPTURE_PASSTHROUGH_PROPS), stored
    assert stored == {
        "quote": "q-2949",
        "when": "2026-01-01",
        "search_keys": "a b",
        "source_turn_id": "turn-2949",
        "span_start": 0,
        "span_end": 5,
    }, stored


def test_capture_w5_phase_c_ep_on_ingest_calibrates_wired_claims(sdk, monkeypatch):
    """W5 Phase C (#2104, indicator 3 / E2E-5 acceptance): EP-on-ingest is
    USER-VISIBLE — the pre-ingestion (uncalibrated, has_ep False) state
    DIFFERS from the post-ingest state (extracted claims recall with real EP
    posteriors).

    ROOT CAUSE (Phase C): capture wrote extracted claims via the #131 draft
    default and wired their IMPL/NAND operators as draft (#780 extraction
    operators) — EP's BFS expansion excludes draft subgraphs
    (include_draft=False default), so the ingest EP pass could never
    calibrate the captured claims (has_ep False — structurally). Phase C
    promotes the extracted claims AND their operators to live on the capture
    path ONLY (never the create_point global default), then runs a BOUNDED
    ingest EP pass (mode=local — dirty-root refresh, never full-graph) at
    the END of the capture write path.

    The M2 echo lane is used so the conversation produces a WIRED claim pair
    (IMPL operator): operator-less claims have no EP factors and honestly
    stay uncalibrated (the trivial stamp covers lastDreamedAt only —
    anti-gaming, no fabricated α/β)."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "The auth dead-end is the top issue "
                                     "because it blocks every deploy."},
        {"role": "assistant", "content": "Therefore we should ship serve "
                                           "--http first."},
    ]
    res = sdk._capture_session(conv)
    assert res["ok"] is True, res
    ids = [p["id"] for p in res["points"]]
    assert len(ids) >= 2, res
    proj = sdk._get_proj()

    # 1) The extracted (non-episodic) claim points are LIVE at capture ...
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN n.id, n.status",
        params={"ids": ids},
    ).result_set
    by_id = {r[0]: r[1] for r in rows}
    assert set(by_id) == set(ids), f"extracted points missing: {set(ids) - set(by_id)}"
    assert all(st == "live" for st in by_id.values()), by_id
    # ... with their capture operators (a live claim wired through a draft
    # operator stays EP-inert — the #780 live-only BFS never selects it).
    op_rows = proj.g.query(
        "MATCH (o:Point {is_operator:true})-[:IMPL|NAND]->(c:Point) "
        "WHERE c.id IN $ids RETURN DISTINCT o.id, o.status",
        params={"ids": ids},
    ).result_set
    assert op_rows, "the cue-word conversation must produce capture operators"
    assert all(st == "live" for _oid, st in op_rows), op_rows
    # ... while the episodic turn stream STAYS draft (turn stream, not beliefs).
    turn_rows = proj.g.query(
        "MATCH (t:Point) WHERE t.is_episodic = true RETURN DISTINCT t.status"
    ).result_set
    assert turn_rows and all(st == "draft" for (st,) in turn_rows), turn_rows

# 2) The bounded ingest EP pass calibrated the wired claims: stored α/β
    # (has_ep True — the pre-ingestion uncalibrated state has DIFFERED) and
    # the user-visible confidence surface (get_confidence) reads real
    # posteriors, not the unmeasured Beta(1,1) default.
    cal = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND "
        "(n.posterior_alpha IS NOT NULL OR n.ep_alpha IS NOT NULL) "
        "RETURN count(n)",
        params={"ids": ids},
    ).result_set
    assert cal[0][0] == len(ids), \
        f"every wired claim must calibrate post-ingest ({cal[0][0]}/{len(ids)})"
    for pid in ids:
        conf = sdk._get_confidence(pid, require_calibration=False)
        assert conf.get("mean") is not None, conf
        assert conf.get("variance") is not None, conf
        assert conf.get("effective_n") is not None and conf["effective_n"] > 0, conf

    # 3) Negative control — capture-scoped promotion must NOT leak into the
    # ordinary create path: a claim created as an EXPLICIT draft (since #1088
    # a no-status create_point is LIVE, so a draft has to be asked for) stays
    # EP-inert (no persisted α/β) after the same local dream.
    draft_pid = sdk._create_point(
        "statement", "a non-captured draft claim stays EP-inert",
        status="draft")["id"]
    sdk._dream(mode="local", require_calibration=False, warm_start=False)
    drow = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN n.status, "
        "(n.posterior_alpha IS NOT NULL OR n.ep_alpha IS NOT NULL)",
        params={"id": draft_pid},
    ).result_set
    assert drow[0][0] == "draft" and drow[0][1] is False, \
        f"capture-scoped promotion leaked into the ordinary create path: {drow}"


def test_capture_w5_phase_c_promotion_is_rebuild_durable(tmp_path, monkeypatch):
    """W5 Phase C review P1: the draft->live promotion must be REBUILD-
    DURABLE — the raw status flip alone would revert on JSONL replay (the
    #548 log snapshotted draft at PointAdded). The PointPromoted /
    OperatorPromoted events (full live snapshots) must be journaled so a
    wipe+rebuild (fold over the log) restores the claims AND their capture
    operators as live."""
    from tortoise.log import EventLog

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "replay.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        conv = [
            {"role": "user", "content": "The auth dead-end is the top issue "
                                         "because it blocks every deploy."},
            {"role": "assistant", "content": "Therefore we should ship serve "
                                               "--http first."},
        ]
        res = sdk._capture_session(conv)
        assert res["ok"] is True, res
        ids = [p["id"] for p in res["points"]]
        assert len(ids) >= 2, res

        events_list = EventLog(events / "events.jsonl").read_all()
        # 1) The durable log carries the promotion events WITH live snapshots.
        promos = [e for e in events_list if e.get("type") == "PointPromoted"]
        assert promos, "PointPromoted events must be journaled"
        promoted_ids = {e["point"]["id"] for e in promos}
        assert set(ids) <= promoted_ids, (
            f"all extracted claims promoted in the log: {set(ids) - promoted_ids}")
        assert all(e["point"].get("status") == "live" for e in promos),             "the PointPromoted snapshot must carry the LIVE state"
        op_promos = [e for e in events_list if e.get("type") == "OperatorPromoted"]
        assert op_promos, "OperatorPromoted events must be journaled"
        assert all(e["point"].get("status") == "live" for e in op_promos),             "the OperatorPromoted snapshot must carry the LIVE state"

        # 2) A wipe+rebuild (replay the log through a FRESH projection —
        #    the documented recovery path, backup.py: proj.apply(ev) per
        #    event) restores the claims and operators as live, not draft.
        rebuilt_db = str(tmp_path / "rebuilt.db")
        rebuilt = TortoiseSDK(db_path=rebuilt_db)
        try:
            rproj = rebuilt._get_proj()
            for ev in events_list:
                rproj.apply(ev)
            rows = rproj.g.query(
                "MATCH (n:Point) WHERE n.id IN $ids RETURN n.id, n.status",
                params={"ids": list(ids)},
            ).result_set
            rebuilt_by_id = {r[0]: r[1] for r in rows}
            for pid in ids:
                assert rebuilt_by_id.get(pid) == "live", \
                    f"rebuild must restore claim {pid} as live " \
                    f"(got {rebuilt_by_id.get(pid)})"
            for e in op_promos:
                oid = e["point"]["id"]
                orow = rproj.g.query(
                    "MATCH (n:Point {id:$id}) RETURN n.status, "
                    "n.is_operator, n.op_type",
                    params={"id": oid},
                ).result_set
                # LIVE status AND operator identity survive rebuild — the
                # status-SET-only replay must NOT recompute is_operator/
                # op_type from the flat snapshot (#2256 review P1: a full
                # upsert would silently convert operators to claims).
                assert orow, f"operator {oid} missing after rebuild"
                assert orow[0][0] == "live", \
                    f"rebuild must restore operator {oid} as live (got {orow})"
                assert orow[0][1] is True, \
                    f"rebuild must keep operator {oid} is_operator (got {orow})"
                assert orow[0][2] in ("IMPL", "NAND"), \
                    f"rebuild must keep operator {oid} op_type (got {orow})"
        finally:
            rebuilt.close()
    finally:
        sdk.close()

    
def test_capture_promotes_a_multi_labelled_endpoint_operator_once(
        tmp_path, monkeypatch):
    """#7853 review P2-1: the per-label sweep must journal ONE promotion per
    operator.

    A multi-labelled endpoint (``:Point:Object`` — the shape ``sdk.py``'s
    entity write and ``mcp_server`` model) matches the ``Point`` AND the
    ``Object`` sweep, so an un-deduped row list promotes the SAME operator
    twice and journals ``OperatorPromoted`` twice for one id — breaking the
    invariant ``compute_confidence``'s write-back asserts (the journal set
    equals the committed set, #395).
    """
    from tortoise.log import EventLog
    from tortoise.sdk import _apply_capture_ingest_ep

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "multi.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        proj = sdk._get_proj()
        # ONE endpoint carrying BOTH labels, wired to a draft IMPL operator.
        proj.g.query(
            "CREATE (n:Point:Object {id:'multi-1', name:'m', "
            "status:'draft'})")
        proj.g.query(
            "CREATE (o:Point {id:'op-multi-1', is_operator:true, "
            "op_type:'IMPL', status:'draft'})")
        proj.g.query(
            "MATCH (o:Point {id:'op-multi-1'}), (c {id:'multi-1'}) "
            "CREATE (o)-[:IMPL {idx:0}]->(c) "
            "CREATE (c)-[:INPUT {idx:0}]->(o)")
        # The promotion happens before the ingest EP pass; stub the pass so
        # the test measures the SWEEP, not EP cost.
        monkeypatch.setattr(sdk, "_dream", lambda **kw: {})
        # #1088 signature: ``promotion_ids`` is the minted-claim set this call
        # may promote. The operator below is reached through the CLAIM join
        # (it was not created by this capture), so ``operator_ids`` stays
        # empty and the row can only arrive via the per-label sweep — which
        # is exactly what the dedup assertion measures.
        _apply_capture_ingest_ep(sdk, ["multi-1"],
                                 promotion_ids=["multi-1"], operator_ids=[])
    finally:
        sdk.close()

    promos = [e for e in EventLog(events / "events.jsonl").read_all()
              if e.get("type") == "OperatorPromoted"]
    assert [e["id"] for e in promos] == ["op-multi-1"], (
        f"exactly one OperatorPromoted for the operator, got {promos}")


def test_capture_w5_phase_c_full_dream_effective_post_capture(sdk, monkeypatch):
    """W5 Phase C (#2104): promotion makes the W2 runner's post-capture full
    dream EFFECTIVE — pre-fix a capture-then-dream(full=True) sequence was
    structurally total_affected 0 / coverage 0.0 (draft subgraphs excluded by
    EP's BFS, #780). Post-fix the same sequence reaches the captured claims."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "The auth dead-end is the top issue "
                                     "because it blocks every deploy."},
        {"role": "assistant", "content": "Therefore we should ship serve "
                                           "--http first."},
    ]
    res = sdk._capture_session(conv)
    assert res["ok"] is True and res["extracted"] >= 2
    d = sdk._dream(full=True, require_calibration=False, warm_start=False)
    assert d.get("total_affected") >= 2, d
    assert d.get("coverage") > 0.0, d


def test_capture_session_turns_are_speaker_tagged(sdk):
    sdk._capture_session(CONV)
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.speaker ORDER BY t.id"
    ).result_set
    assert [r[0] for r in rows] == ["user", "assistant", "user"]


def test_capture_session_idempotent(sdk):
    sdk._capture_session(CONV)
    sid = sdk._get_proj().g.query("MATCH (s:Session) RETURN s.id").result_set[0][0]
    sdk._capture_session(CONV, session_id=sid)  # re-capture same session
    proj = sdk._get_proj()
    turns = proj.g.query("MATCH (t:Point {pointKind:'event'}) RETURN count(t)").result_set
    assert turns[0][0] == 3, "re-capture must not duplicate turn points"


def test_capture_session_no_provider_stores_turns(sdk, no_provider_keys):
    """#3892 (owner ruling 2026-09-18): no provider key NO LONGER refuses the
    capture — the key gates EXTRACTION, not storage. The full keyless write
    behaviour is pinned by
    ``test_keyless_capture_stores_turns_and_stays_searchable``; this test
    keeps the PRE-WRITE contract: an EMPTY conversation stores nothing (no
    Session stub) and is still reported through the structured #1529 empty
    receipt (ok=False), never a raise and never a silent 0.

    Supersedes the pre-#3892 ``..._fails_closed`` expectation (ValueError
    before any write), which the owner's ruling reversed."""
    res = sdk._capture_session(CONV)
    assert res["ok"] is True
    assert res["extraction_mode"] == "no-provider"
    # P1 #1529: the empty/blank gate still precedes every write — an EMPTY
    # conversation keylessly stores NOTHING (turns=0, no Session stub) and
    # returns the structured empty receipt rather than raising.
    empty = sdk._capture_session([])
    assert empty["ok"] is False
    assert empty["extraction_mode"] == "empty"
    assert empty["turns"] == 0
    assert empty["errors"]
    sessions = sdk._get_proj().g.query(
        "MATCH (s:Session) RETURN count(s)").result_set[0][0]
    assert sessions == 1, "the empty gate must not write a Session stub"


def test_keyless_capture_stores_turns_and_stays_searchable(sdk, no_provider_keys):
    """#3892: with ALL provider keys absent, a capture still STORES its turns
    — the Session is merged and the mechanical turn Points (+ CONTAINS edges)
    are written by the unchanged loop — ONLY the LLM extraction into memory
    points is skipped, the receipt says so truthfully, and the stored turns
    are then surfaced by a KEYLESS search.

    Before #3892 this call raised ``ValueError`` BEFORE any write, so the
    session existed nowhere but the harness JSONL and no retrieval could ever
    return it (the local capture lane was write-only by construction).

    NO LLM runs anywhere in this test: every provider key is absent AND the
    mock seam is cleared, so any extraction attempt would fail loudly rather
    than quietly serve a mock."""
    # Guard the test's own premise: no extractor can be built at all.
    from tortoise.sdk import _build_session_llm_extractor
    assert _build_session_llm_extractor() is None, "keys leaked into the test"

    sid = "sess-3892-keyless"
    res = sdk._capture_session(CONV, session_id=sid)

    # ── (4) the receipt is truthful ─────────────────────────────────────
    assert res["session_id"] == sid
    assert res["ok"] is True, res
    assert res["turns"] == len(CONV)
    assert res["extracted"] == 0
    assert res["points"] == []
    assert res["extraction_mode"] == "no-provider", res["extraction_mode"]
    assert res["errors"] == []
    assert res["warnings"], "a keyless capture must never be silent"
    assert any("provider key" in w for w in res["warnings"]), res["warnings"]

    proj = sdk._get_proj()

    # ── (1) the Session exists and N turn Points carry the right shape ──
    n_sessions = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN count(s)",
        params={"sid": sid}).result_set[0][0]
    assert n_sessions == 1
    turns = proj.g.query(
        "MATCH (t:Point) WHERE t.id STARTS WITH $p "
        "RETURN t.id, t.pointKind, t.is_episodic, t.status "
        "ORDER BY t.id",
        params={"p": f"{sid}_t"}).result_set
    assert [r[0] for r in turns] == [f"{sid}_t{i}" for i in range(len(CONV))]
    for pid, kind, episodic, status in turns:
        assert kind == "event", (pid, kind)
        assert episodic is True, (pid, episodic)
        assert status == "draft", (pid, status)

    # ── (2) N CONTAINS edges ────────────────────────────────────────────
    edges = proj.g.query(
        "MATCH (:Session {id:$sid})-[:CONTAINS]->(t:Point) RETURN count(t)",
        params={"sid": sid}).result_set[0][0]
    assert edges == len(CONV)

    # ── (3) a KEYLESS search returns them ───────────────────────────────
    # Same shared point fetch the /v1/search payload uses. Retried: the
    # embedded engine degrades PER STRATEGY (one leg down, the others
    # continue), so a partial pool is the known flake class — the assertion
    # is on the REQUIRED id, never merely on a non-empty pool.
    want = f"{sid}_t0"
    hits: list[dict] = []
    for _ in range(3):
        hits = sdk._tortoise_fts_query("auth dead-end", limit=40,
                                      include_terminal=True)
        if want in {str(h.get("id")) for h in hits}:
            break
    assert want in {str(h.get("id")) for h in hits}, \
        f"keyless search did not surface the stored turn: {hits}"


def test_keyless_capture_is_extraction_upgradable_with_a_key(
        sdk, monkeypatch, no_provider_keys):
    """#3892/#3996: a keyless capture must NOT block the later extraction of
    the same session once a key exists.

    The keyless attempt records ``capture_ok=False`` + ``capture_extractor=
    "none"`` — no extraction lane ran — which is exactly what the #2335
    TRUE-retry gate consumes, so adding a key and re-capturing the same
    ``session_id`` EXTRACTS instead of silently replaying. (Had the keyless
    attempt recorded ``capture_ok=True`` / lane ``v2``,
    ``retry_failed_capture`` would be False and the re-capture would report
    ``extracted: 0`` with ``extraction_mode: "replayed"`` — leaving the stored
    session permanently points-less.)

    No network and no real provider: the "key appearing" is the offline
    MockModel seam appearing."""
    sid = "sess-3892-upgrade"
    first = sdk._capture_session(CONV, session_id=sid)
    assert first["extraction_mode"] == "no-provider"
    assert first["extracted"] == 0

    proj = sdk._get_proj()
    prior_ok, prior_lane = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": sid}).result_set[0]
    assert prior_ok is False, f"a keyless capture must not record success: {prior_ok!r}"
    assert prior_lane == "none", prior_lane

    # The key appears (offline seam — still no LLM, no network).
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    second = sdk._capture_session(CONV, session_id=sid)
    assert second["extraction_mode"] == "llm:mock", second["extraction_mode"]
    assert second["extracted"] >= 1, second
    # The re-attempt is convergent: the deterministic turn ids are reused,
    # so no duplicate turn Points land (#1727/#2335 partial-write policy).
    turns = proj.g.query(
        "MATCH (t:Point) WHERE t.id STARTS WITH $p RETURN count(t)",
        params={"p": f"{sid}_t"}).result_set[0][0]
    assert turns == len(CONV), turns


def test_m2_lane_refuses_the_keyless_retry_and_says_so(
        sdk, monkeypatch, no_provider_keys):
    """#3892 (review cycles 2/4/5): the #2335 retry gate's m2 exclusion is
    KEPT for a keyless prior. M2 dedups per-capture only, and a claim minted
    by a crashed or concurrent attempt is not yet ``:CONTAINS``-wired, so no
    post-hoc graph read can prove a session claim-free — the safety argument
    for admitting the m2 retry was unverifiable (review cycle 5 reproduced
    duplicate claim nodes under it).

    What must NOT happen is a silent, misleading replay: the receipt carries
    an additive warning naming the keyless-pending state and the remedy."""
    sid = "sess-3892-m2-refused"
    first = sdk._capture_session(CONV, session_id=sid)
    assert first["extraction_mode"] == "no-provider"
    assert first["extracted"] == 0

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    second = sdk._capture_session(CONV, session_id=sid)
    assert second["extraction_mode"] == "replayed", second["extraction_mode"]
    assert second["extracted"] == 0
    assert any("TORTOISE_SESSION_EXTRACTOR=m2" in w
               for w in second["warnings"]), second["warnings"]
    assert any("stored WITHOUT a provider key" in w
               for w in second["warnings"]), second["warnings"]
    # The refused retry minted no non-episodic claim.
    claims = sdk._get_proj().g.query(
        "MATCH (:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE p.is_episodic IS NULL OR p.is_episodic = false "
        "RETURN count(p)", params={"sid": sid}).result_set[0][0]
    assert claims == 0, claims


def test_keyless_recapture_does_not_remint_the_session_event(
        sdk, no_provider_keys):
    """#3892 (review cycle 2, P3): a keyless RE-capture extracts nothing, so
    there is nothing to stamp — it must NOT re-run the sessionCaptured Event
    mint (which re-journals EventRecorded and refreshes startedAt per call).
    The Event count stays 1 across repeated keyless captures."""
    sid = "sess-3892-remint"
    sdk._capture_session(CONV, session_id=sid)
    proj = sdk._get_proj()
    first_started = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.startedAt"
    ).result_set[0][0]
    sdk._capture_session(CONV, session_id=sid)
    sdk._capture_session(CONV, session_id=sid)
    rows = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) "
        "RETURN count(e), collect(e.startedAt)").result_set[0]
    assert rows[0] == 1, f"keyless re-captures re-minted the Event: {rows}"
    assert rows[1] == [first_started], (
        f"keyless re-capture refreshed startedAt: {rows[1]}")


def test_keyless_recapture_never_clobbers_a_recorded_lane(
        sdk, monkeypatch, no_provider_keys):
    """#3892 (review cycle 3, P2): a keyless re-capture of a session whose
    prior KEYED attempt FAILED must record NOTHING — the prior lane is the
    evidence the #2473 M2 exclusion reads ("live content-addressed claims a
    non-convergent M2 re-run must not touch"). Overwriting it with "none"
    would re-admit exactly that re-run.

    No LLM runs: the keyless legs are keyless, and the final M2-lane leg is
    the offline MockModel seam (a REPLAY, so no extraction happens at all)."""
    sid = "sess-3892-lane-preserve"
    sdk._capture_session(CONV, session_id=sid)
    proj = sdk._get_proj()
    # Simulate the prior attempt: a FAILED v2 capture (live claims, lane v2).
    proj.g.query(
        "MATCH (s:Session {id:$sid}) "
        "SET s.capture_ok=false, s.capture_extractor='v2'",
        params={"sid": sid})

    # A keyless re-capture must NOT rewrite that record.
    res = sdk._capture_session(CONV, session_id=sid)
    assert res["extraction_mode"] == "no-provider"
    ok, lane = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": sid}).result_set[0]
    assert (ok, lane) == (False, "v2"), (ok, lane)

    # ... therefore the M2 exclusion still holds: a keyed M2 re-capture
    # REPLAYS instead of re-running the non-convergent lane over the prior
    # attempt's claims.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    again = sdk._capture_session(CONV, session_id=sid)
    assert again["extraction_mode"] == "replayed", again["extraction_mode"]
    assert again["extracted"] == 0


def test_capture_session_llm_points_fresh_per_capture(sdk, monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")  # M2-mock-specific
    """#822: M2 extraction mints a fresh ULID per Point per capture —
    content-hash dedup is a later pipeline stage (epic #909 W-2 #784)."""
    sdk._capture_session(CONV)
    sdk._capture_session(CONV)
    stmt = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.pointKind IS NULL RETURN count(p)"
    ).result_set
    # 4 LLM points per capture (one per sentence; "ok" is below the 3-char
    # utterance floor) × 2 captures — no dedup (M2 mock semantics, untyped).
    assert stmt[0][0] == 8, f"expected 8 fresh M2 LLM points, got {stmt[0][0]}"


def test_capture_session_turn_cap(sdk):
    with pytest.raises(ValueError, match="turn cap"):
        sdk._capture_session([{"role": "user", "content": "x"}] * 201, max_turns=200)


def test_capture_session_turn_cap_record(sdk, caplog):
    """#2335 WI-1c: the self-host turn-cap refusal emits a structured record
    (turns/cap) — the sdk-lane twin of the hosted record."""
    import logging
    with caplog.at_level(logging.WARNING, logger="tortoise.sdk"), \
            pytest.raises(ValueError, match="turn cap"):
        sdk._capture_session(
            [{"role": "user", "content": "x"}] * 201, max_turns=200)
    hits = [r.getMessage() for r in caplog.records
            if "turn_cap_exceeded" in r.getMessage()]
    assert hits, "the sdk turn-cap refusal must emit a structured record"
    assert "turns=201" in hits[0] and "cap=200" in hits[0], hits[0]


def test_capture_session_creates_event(sdk):
    res = sdk._capture_session(CONV)
    proj = sdk._get_proj()
    events = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set
    assert events[0][0] == 1
    # #1417: provenance is the point's eventId property, NOT an aboutEvent
    # content edge (ONTOLOGY §3.4) — no aboutEvent edges may be minted by the
    # capture path, and every extracted point must carry the event's eventId.
    eid = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set[0][0]
    no_edges = proj.g.query(
        "MATCH ()-[r:aboutEvent]->(:Event {eventKind:'sessionCaptured'}) RETURN count(r)"
    ).result_set
    assert no_edges[0][0] == 0, "capture path must not mint aboutEvent provenance"
    # #2552: the stamp now also covers the capture's reified operator Points,
    # so a count-by-eventId can exceed ``extracted`` when operators exist.
    # Gate on the EXTRACTED ids carrying the eventId (the actual predicate).
    point_ids = [p["id"] for p in res["points"]]
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN n.eventId",
        params={"ids": point_ids},
    ).result_set
    assert len(rows) == len(point_ids)
    assert all(r[0] == eid for r in rows), (
        "every extracted point must carry the sessionCaptured eventId"
    )


def test_capture_session_stamps_operator_event_ids(sdk, monkeypatch):
    """#2552 (layer-2 WIRE — the structural leg): the capture path stamps the
    sessionCaptured eventId on the reified operator Points it writes,
    mirroring the point path, so a committed operator node enters the
    eventId-keyed retrievable memory layer (``WHERE p.eventId IN $eids``).
    Pre-fix operators carried no eventId — the memory layer never admitted
    them and ``operator_counts`` was silently ``{}`` on every real run."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "The auth dead-end is the top issue "
                                     "because it blocks every deploy."},
        {"role": "assistant", "content": "Therefore we should ship serve "
                                           "--http first."},
    ]
    res = sdk._capture_session(conv)
    assert res["ok"] is True, res
    proj = sdk._get_proj()
    eid = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set[0][0]
    rows = proj.g.query(
        "MATCH (o:Point {is_operator:true}) RETURN o.id, o.eventId, o.status"
    ).result_set
    assert rows, "the cue-word conversation must produce capture operators"
    assert all(r[1] == eid for r in rows), (
        f"every reified operator must carry the sessionCaptured eventId: {rows}")
    # ... and the eventId-keyed memory layer admits them (retrievable).
    n = proj.g.query(
        "MATCH (p:Point) WHERE p.eventId = $eid AND p.is_operator = true "
        "RETURN count(p)", params={"eid": eid},
    ).result_set[0][0]
    assert n == len(rows)


def test_capture_session_source_is_agent_session(sdk):
    """#1352: the session Source must be agentSession-typed with capture
    metadata + a references edge to the sessionCaptured Event — not the
    document-typed stub the extraction projection's _link_source default
    auto-creates (title=url, empty contentHash, no metadata)."""
    res = sdk._capture_session(CONV)
    sid = res["session_id"]
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Source {url:$url}) "
        "RETURN s.sourceKind, s.sessionId, s.capturedAt, s.contentHash, "
        "       s.summary, s.topics, s.eventId",
        params={"url": f"session:{sid}"},
    ).result_set
    assert rows, f"no Source at session:{sid}"
    kind, s_sid, captured_at, content_hash, summary, topics, event_id = rows[0]
    assert kind == "agentSession", f"sourceKind must be agentSession, got {kind!r}"
    assert s_sid == sid, "sessionId must mirror the capture session id"
    assert captured_at, "capturedAt must be set"
    assert content_hash, "contentHash must be populated from the transcript"
    assert summary, "summary must be derived from the conversation"
    assert isinstance(topics, list) and topics, "topics must be derived"
    assert event_id, "eventId must reference the sessionCaptured Event"
    # (Source)-[:references]->(sessionCaptured Event)
    refs = proj.g.query(
        "MATCH (s:Source {url:$url})-[:references]->(e:Event) "
        "RETURN e.eventId, e.eventKind",
        params={"url": f"session:{sid}"},
    ).result_set
    assert refs, "Source must reference the sessionCaptured Event"
    assert refs[0][1] == "sessionCaptured", refs
    assert refs[0][0] == event_id, \
        "Source.eventId must match the referenced Event"
    # extractedFrom edges resolve to the TYPED Source (same url)
    ep = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$url}) "
        "RETURN count(DISTINCT s.sourceKind)",
        params={"url": f"session:{sid}"},
    ).result_set
    assert ep[0][0] == 1 and rows[0][0] == "agentSession", \
        "all extracted Points must resolve to the agentSession Source"


def test_capture_session_source_materialized_when_event_write_fails(sdk, monkeypatch):
    """#1352: the Source materialization is independent of the Event write —
    when the sessionCaptured Event write fails (non-fatal), the Source is
    still upgraded to agentSession (just without the references edge)."""

    def boom(*args, **kwargs):
        raise RuntimeError("falkordb down")

    monkeypatch.setattr(sdk, "_create_event", boom)
    res = sdk._capture_session(CONV)
    sid = res["session_id"]
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN s.sourceKind",
        params={"url": f"session:{sid}"},
    ).result_set
    assert rows and rows[0][0] == "agentSession", \
        "Source must be agentSession-typed even when the Event write failed"


def test_capture_session_event_recorded_write_lands(sdk):
    """EventRecorded entity write actually lands: full payload on the Event node."""
    sdk._capture_session(CONV)
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) "
        "RETURN e.eventId, e.id, e.startedAt, e.endedAt"
    ).result_set
    assert len(rows) == 1
    event_id, node_id, started_at, ended_at = rows[0]
    # W5 Phase F (#2104): the sessionCaptured Event id is now DETERMINISTIC
    # (_session_capture_event_id(session_id) = ev_<sha256("sessionCaptured:"+
    # session_id)[:62]> — derived from the capture's idempotency key) so two
    # concurrent fresh-session captures converge on ONE Event node.
    # The old per-capture ULID made the #1727 TOCTOU mint two Events.
    assert event_id.startswith("ev_") and len(event_id) > 40, event_id
    assert not re.match(r"^[0-9a-f]+-[0-9a-f]{12}$", event_id), \
        "the deterministic Event id replaces the per-capture ULID (Phase F)"
    assert node_id == event_id, "Event node id mirrors the EventRecorded eventId"
    assert started_at and ended_at, "timestamps populated from the capture write"


def test_capture_session_event_write_failure_logs_warning(sdk, caplog, monkeypatch):
    """Swallow path is visible: Event write failure logs a warning, capture continues."""

    def boom(*args, **kwargs):
        raise RuntimeError("falkordb down")

    monkeypatch.setattr(sdk, "_create_event", boom)
    with caplog.at_level(logging.WARNING, logger="tortoise.sdk"):
        res = sdk._capture_session(CONV)
    assert res["turns"] == 3, "turn/session writes must still succeed"
    assert res["session_id"].startswith("session_")
    assert any(
        "sessionCaptured" in r.getMessage() and "non-fatal" in r.getMessage()
        for r in caplog.records
    ), caplog.records


def test_capture_session_zero_extraction(sdk):
    """M2 LLM extraction emits one Point per utterance — the deterministic
    regex silence case is gone (#822). An empty conversation still yields 0;
    short/empty turns yield 0 (utterance floor is 3 chars)."""
    plain = [
        {"role": "user", "content": "the weather today is fine"},
        {"role": "assistant", "content": "yes it is"},
    ]
    res = sdk._capture_session(plain)
    # 2 utterances → 2 LLM points (the value gate is epic #909's future
    # value_extractor; M2 is utterance→point).
    assert res["extracted"] == 1, res
    # Empty conversation → 0 extractions, turns still land.
    res = sdk._capture_session([])
    assert res["extracted"] == 0
    sid = res["session_id"]
    proj = sdk._get_proj()
    turns = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
        "RETURN count(t)", params={"sid": sid}
    ).result_set
    assert turns[0][0] == 0
    # Only the two utterance Points from the first capture exist (no epistemic
    # points from the empty capture).
    stmt = proj.g.query(
        "MATCH (p:Point) WHERE p.pointKind = 'statement' RETURN count(p)"
    ).result_set
    assert stmt[0][0] == 1, "the v2-extracted point from the first capture only"


def test_capture_session_contains_edges_when_speaker_repeats(sdk):
    """Repeated speaker tags must NOT conflate turns: one CONTAINS edge per turn.
    P1 #1529: content must be non-blank ("x" is below the 3-char sentence
    floor → the whole-conversation blank gate would fire pre-mutation)."""
    repeat = [{"role": "user", "content": "okay we proceed"}] * 3
    res = sdk._capture_session(repeat)
    sid = res["session_id"]
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
        "RETURN t.id, t.speaker ORDER BY t.id", params={"sid": sid}
    ).result_set
    assert [r[0] for r in rows] == [f"{sid}_t{i}" for i in range(3)]
    assert all(r[1] == "user" for r in rows)


def test_capture_session_contains_edges_to_extractions(sdk):
    """Extraction-side CONTAINS edges: M2 LLM Points must be wired to the
    session, and extraction actually creates the epistemic Points (#822)."""
    res = sdk._capture_session(CONV)
    assert res["extracted"] >= 1, "CONV must produce at least one point each"
    sid = res["session_id"]
    proj = sdk._get_proj()
    # At least one extraction created an untyped (M2) epistemic Point
    kinds = proj.g.query(
        "MATCH (p:Point) WHERE p.pointKind = 'statement' RETURN count(p)"
    ).result_set
    total = kinds[0][0]
    assert total >= 1, "extraction loop must create epistemic Points"
    # Every extracted point is CONTAINS-connected to this session
    connected = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE p.pointKind = 'statement' RETURN collect(p.id)",
        params={"sid": sid},
    ).result_set[0][0]
    assert len(connected) == res["extracted"], \
        f"expected {res['extracted']} extraction edges, got {len(connected)}"
    extracted_ids = {p["id"] for p in res["points"]}
    assert set(connected) == extracted_ids, \
        "CONTAINS edges must cover exactly the extracted points"


def test_capture_session_role_coerced_to_string(sdk):
    """Truthy non-string roles (123, dict) are stored as str() — never raw
    (contradicting the `speaker | string` ontology row) and never crash the
    write mid-loop into a partial session."""
    conv = [
        {"role": 123, "content": "I think the top issue is auth."},
        {"role": {"a": 1}, "content": "we decided to ship serve --http."},
    ]
    res = sdk._capture_session(conv)
    assert res["turns"] == 2, "all turns must complete — no partial session left"
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.speaker ORDER BY t.id"
    ).result_set
    assert [r[0] for r in rows] == ["123", "{'a': 1}"], \
        "non-string roles stored as their str() form"
    # Speaker values are strings (ontology `speaker | string`), extraction still ran
    assert all(isinstance(r[0], str) for r in rows)
    assert res["extracted"] >= 1


def test_capture_session_exactly_at_cap(sdk):
    """len(conversation) == max_turns is accepted (boundary, not an overflow).
    P1 #1529: content must be non-blank so the cap boundary — not the blank
    gate — is what's exercised."""
    conv = [{"role": "user", "content": "okay"}] * 3
    res = sdk._capture_session(conv, max_turns=3)
    assert res["turns"] == 3


def test_capture_session_non_string_content_coerced(sdk):
    """Non-string content (numbers/dicts) is coerced, never crashes mid-write.
    P1 #1529: the single-turn falsy-0 case is BLANK (whole-conversation
    transcript is empty) → the empty gate fires pre-mutation — covered by
    test_capture_session_blank_conversation_fails_closed; this test keeps the
    non-blank mixed-conversation coercion lock (#721)."""
    conv = [
        {"role": "user", "content": 12345},
        {"role": "assistant", "content": {"text": "we decided to ship v2"}},
    ]
    res = sdk._capture_session(conv)
    assert res["turns"] == 2, "all turns must complete — no partial session left"
    rows = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content ORDER BY t.id"
    ).result_set
    assert rows[0][0] == "[user] 12345", "int content stored as its str() form"
    assert rows[1][0] == "[assistant] {'text': 'we decided to ship v2'}", \
        "dict content stored as its str() form"


def test_capture_session_long_turn_extracts_only_stored_text(sdk, monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")  # M2-mock-specific
    """#721 provenance: extraction scans the STORED (truncated) turn text.
    A turn over the cap stores a MARKED window (#4897); a phrase past the cut
    must NOT be extracted — its source text exists in no stored turn. Every
    extracted phrase must be present in the stored turn text."""
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, _clip_capture_turn_content
    # One claim inside the 5000-char window (positive control) + trigger-free
    # padding to push a second claim past the cut. Padding must not match any
    # decision/claim regex so the past-cut claim is the only candidate for the
    # claims patterns (the per-turn cap would otherwise eat it — #721).
    lead = "I believe the root cause is known. "
    # The filler carries NO sentence break ON PURPOSE. The extractor emits one
    # candidate per sentence and every candidate costs a point write (and, on
    # the dense lane, an embedding), so the previous "plain filler text without
    # triggers. " x 145 shape minted **138 points** for a test that inspects two
    # of them — measured 11.3 s wall on the keyword-only local lane vs 4.5 s for
    # the shape below, and on the CI pool runners that multiplier put this test
    # on the 300 s per-test budget, where it tripped it: test-slow (c) and (e)
    # both red with "Failed: Timeout (>300.0s) from pytest-timeout" (#10010 CI
    # run 40861737614), and the same nodeid times out on `main` (run 40796571501).
    # One period-free filler crosses the same 5000-char cap with **2** candidate
    # points and every assertion below is unchanged — so keep it period-free.
    pad = "plain filler text without triggers "
    assert not re.search(r"(?:let'?s|we will|we should|I will|I'm going to|decided|decision|I think|I believe|my understanding is|the problem is|the key insight|evidence suggests|data shows|we found that|this means|plan is|next steps?:|action item:)", pad, re.I)
    before = lead + pad * ((5000 + 200) // len(pad) + 1)  # past the cap, see the assert below
    assert len(before) > 5000
    assert "." not in pad, (
        "the filler must stay a SINGLE sentence — a period splits it into one "
        "candidate per repetition and puts this test back on the 300 s budget"
    )
    past_cut = "evidence suggests the fix landed."
    content = before + past_cut
    res = sdk._capture_session([{"role": "user", "content": content}])
    proj = sdk._get_proj()
    turn = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
    ).result_set[0][0]
    assert turn == "[user] " + _clip_capture_turn_content(content), \
        "stored turn text is the MARKED window, not a silent 5000-char cut"
    assert _CAPTURE_TRUNCATION_SENTINEL in turn, \
        "a cut turn must carry the truncation marker (#4897)"
    assert f"original length {len(content)}" in turn, \
        "the marker must record the turn's TRUE length (#4897)"
    # Extraction still runs on the stored window (positive control).
    assert any("root cause is known" in p["text"] for p in res["points"]), \
        "claims inside the 5000-char window must still be extracted"
    # Provenance holds: every extracted phrase exists within the stored turn.
    for p in res["points"]:
        assert p["text"] in turn, \
            f"extracted {p['text']!r} not present in stored (truncated) turn"
    # The phrase past the 5000-char cut is NOT extracted (old code did).
    assert not any("fix landed" in p["text"] for p in res["points"]), \
        "phrases past the 5000-char cut must not be extracted"


def test_capture_session_falsy_non_string_content_not_swallowed(sdk):
    """Falsy non-strings (0/False/{}/[]) survive coercion — no `or ""` swallow."""
    conv = [
        {"role": "user", "content": 0},
        {"role": "assistant", "content": False},
        {"role": "user", "content": {}},
        {"role": "assistant", "content": []},
        {"role": "user", "content": None},
    ]
    res = sdk._capture_session(conv)
    assert res["turns"] == 5, "all turns must complete — no partial session left"
    rows = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content ORDER BY t.id"
    ).result_set
    assert rows[0][0] == "[user] 0", "0 stored as its str() form, not swallowed"
    assert rows[1][0] == "[assistant] False", \
        "False stored as its str() form, not swallowed"
    assert rows[2][0] == "[user] {}", "{} stored as its str() form, not swallowed"
    assert rows[3][0] == "[assistant] []", "[] stored as its str() form, not swallowed"
    assert rows[4][0] == "[user] ", "None degrades to empty string"


# ── E2E-6: Semantic connections (Event→Object) ──────────────────────────
#
# ONTOLOGY v3.2 §3.2 (issue #214) removed the INSTANTIATES predicate from
# the valid-predicate vocabulary; the canonical Event→Object connection is
# the aboutObject edge (#281 re-scope). These tests assert the canonical
# aboutObject edge produced by the capture surface (capture_session →
# create_about_edge / create_event) and guard that no INSTANTIATES edge is
# created anywhere in the graph these tests touch. The session-indexer's
# legacy INSTANTIATES producer (_connect_issue_objects, sdk.py) is still
# pending #281's swap on origin/main; its compliance with #214 is #281's
# test scope, not asserted here.


def test_capture_session_event_object_canonical_about_edge(sdk):
    """E2E-6: sessionCaptured Event → Object semantic connection is the
    canonical aboutObject edge — traversable both directions, and the dead
    INSTANTIATES predicate is not emitted by the canonical producer."""
    # 1. Session pipeline creates the sessionCaptured Event.
    sdk._capture_session(CONV)
    proj = sdk._get_proj()
    ev = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId, e.id"
    ).result_set
    assert ev, "capture_session must create the sessionCaptured Event"
    eid, euid = ev[0]
    assert euid == eid, "Event node id mirrors the EventRecorded eventId"

    # 2. Object the session was about (canonical ObjectRegistered event).
    obj = sdk._create_object("license-research", "skill")

    # 3. Canonical semantic connection: (Event)-[:aboutObject]->(Object).
    #    create_event(aboutObject=…) wires this exact edge; use the same
    #    producer primitive the capture flow calls.
    assert proj.create_about_edge(eid, obj["id"], "aboutObject") is True
    conn = proj.g.query(
        "MATCH (e:Event {eventId:$eid})-[:aboutObject]->(o:Object {id:$oid}) "
        "RETURN o.name, o.objectKind",
        params={"eid": eid, "oid": obj["id"]},
    ).result_set
    assert conn == [["license-research", "skill"]], f"aboutObject miss: {conn}"

    # 4. Backward traversal: Object → Event (graph queryable both ways).
    back = proj.g.query(
        "MATCH (o:Object {id:$oid})<-[:aboutObject]-(e:Event) RETURN e.eventId",
        params={"oid": obj["id"]},
    ).result_set
    assert back and back[0][0] == eid, f"reverse traversal miss: {back}"

    # 5. Removed-predicate guard (#214): no INSTANTIATES edge anywhere in
    #    this graph. Scoped to the capture surface this test drives — the
    #    index flow's legacy producer is #281's test scope.
    dead = proj.g.query(
        f"MATCH ()-[:{_LEGACY_INSTANTIATES}]->() RETURN count(*)",
    ).result_set
    assert dead[0][0] == 0, "INSTANTIATES was removed from ONTOLOGY v3.2 §3.2"


def test_create_event_wires_about_object_by_name(sdk):
    """E2E-6 companion: create_event(aboutObject=<name>) — the wiring the
    session-capture flow uses once #281 lands — resolves an existing Object
    by name and produces the canonical aboutObject edge."""
    sdk._create_object("license-research", "skill")
    ev = sdk._create_event("session-s1", "sessionCaptured",
                          aboutObject="license-research")
    proj = sdk._get_proj()
    conn = proj.g.query(
        "MATCH (e:Event {eventId:$eid})-[:aboutObject]->(o:Object) "
        "RETURN o.name, o.objectKind",
        params={"eid": ev["eventId"]},
    ).result_set
    assert conn == [["license-research", "skill"]], f"name-resolved aboutObject miss: {conn}"


# ── #1194: relation-stage flood cap — the pre-write estimate stays a true ceiling


class _PermissiveRelationModel:
    """Relation model returning EVERY ordered pair (i→j) — the O(n²) flood a
    permissive real model can emit. MockModel's cue-word sparsity hides this in
    the other tests; a real model has no prompt-enforced cap (extractor.py
    _RelationStage.run returns the raw relations list)."""

    id = "perm-relations"

    def complete(self, *, system, user):
        pts = json.loads(user)["points"]
        n = len(pts)
        return json.dumps({"relations": [
            {"op_type": "IMPL", "src": i, "dst": j}
            for i in range(n) for j in range(n) if i != j
        ]})


class _CountingAPI:
    """Duck-typed EventAPI recording point/operator counts (extractor only
    calls add_point/add_operator in transcript mode)."""

    def __init__(self):
        self.points = 0
        self.operators = 0
        self.ids = []

    def add_point(self, content, provenance, **fields):
        self.points += 1
        self.ids.append(f"p{self.points}")
        return self.ids[-1]

    def add_operator(self, op_type, args, provenance):
        self.operators += 1


def test_session_relation_flood_capped_estimate_is_true_ceiling():
    """#1194: a permissive relation model emitting O(n²) relations must not
    write more operator nodes than the pre-write estimate counted. The
    extractor dedupes + clamps operators ≤ points, so actual node writes
    (points + operators) stay ≤ estimate (2 × sentences) — the 402 flood
    gate the estimate feeds remains a true upper bound on node writes.

    10 points → the permissive model emits 90 relations; without the cap that
    is 90 IMPL operator nodes (non-episodic Points counted by the quota) vs
    an estimate of 2 × 10 = 20 — a silent gate bypass. With the cap, operators
    are held at ≤ points and the estimate holds."""
    from tortoise.extractor import LLMExtractor, MockModel
    from tortoise.sdk import _session_llm_transcript

    conversation = [
        {"role": "user", "content": f"sentence number {i} about the topic."}
        for i in range(10)
    ]
    transcript, est = _session_llm_transcript(conversation)
    assert est == 20, f"expected 2×10 sentences estimate, got {est}"

    ex = LLMExtractor(MockModel("mock-point"), _PermissiveRelationModel())
    api = _CountingAPI()
    ex.run(transcript, "src-test", api)

    assert api.points == 10, api.points
    # the O(n²) flood (90 relations) is clamped to the estimate's ceiling
    assert api.operators <= api.points, (
        f"operator flood escaped the cap: {api.operators} > {api.points} points")
    assert api.points + api.operators <= est, (
        f"estimate {est} < actual nodes {api.points + api.operators}")


# ── #1350: v2 capture (the default since this wiring) ─────────────────

def test_capture_session_v2_default_routes_and_writes(sdk):
    """#1350: capture runs the v2 5-stage extractor by default — the mocked
    v2 output (one statement point) lands with the session CONTAINS + the
    session Source extractedFrom link + eventId provenance."""
    import os
    os.environ.pop("TORTOISE_SESSION_EXTRACTOR", None)
    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert res["extracted"] >= 1
    proj = sdk._get_proj()
    sid = res["session_id"]
    # the extracted statement point carries the eventId provenance stamp
    stmt = proj.g.query(
        "MATCH (p:Point {pointKind:'statement'}) RETURN p.id, p.eventId"
    ).result_set
    assert stmt and stmt[0][1], "v2 extracted point must be eventId-stamped"
    # the session Source link (extractedFrom) resolves
    src = proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN count(*)",
        params={"url": f"session:{sid}"}).result_set
    assert src[0][0] == 1, "session Source must exist"


def test_capture_session_v2_mock_seam_satisfies_provider_gate(
        sdk, monkeypatch, no_provider_keys):
    """#1468: TORTOISE_SESSION_LLM_MOCK=1 must satisfy _extract_session_v2's
    provider gate even with ALL provider keys absent — the hosted e2e server
    scrubs keys and runs the offline seam. The gate previously checked only
    keys (contradicting its own error message), raising ValueError → HTTP 500
    on POST /v1/sessions. Padded value (" 1 ") must also satisfy the gate
    (normalized like the sibling gates — strict == "1" would diverge the
    inner gate from the outer gates and 500 again)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", " 1 ")
    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert res["extracted"] >= 1


def test_capture_session_v2_default_adapter_is_uncapped(sdk, monkeypatch):
    """#1468: the v2 extractor's DEFAULT adapter (no TORTOISE_EXTRACT_MODEL
    override) must be the production in-module adapter with an UNCAPPED
    output budget — never the test-only tests.model_adapters.MODELS
    (ModuleNotFoundError on the hosted server → HTTP 500 on POST /v1/sessions),
    and never the capped 4000-token default (the 5-stage extractor truncates
    and silently loses chunks)."""
    from tortoise import sdk as sdk_module
    from tortoise.sdk import _V2SessionMock

    # Clear the autouse mock seam + install a provider key so the real
    # (non-mock) branch of _extract_session_v2 runs.
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-1468")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACT_MODEL", raising=False)

    captured = {}

    def _fake_model_adapter(model_id, max_tokens=4000, temperature=0.0):
        captured["model_id"] = model_id
        captured["max_tokens"] = max_tokens
        captured["temperature"] = temperature
        return _V2SessionMock()  # offline stand-in with the real complete() contract

    monkeypatch.setattr(sdk_module, "_model_adapter", _fake_model_adapter)

    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert captured["model_id"] == "deepseek/deepseek-v4-flash"
    assert captured["max_tokens"] is None, (
        "v2 default must be UNCAPPED (max_tokens=None) — capped adapters "
        "truncate and silently lose chunks (#1468)")
    assert captured["temperature"] == 0.0
    assert res["extracted"] >= 1


def test_capture_session_v2_extract_model_override_stays_capped(sdk, monkeypatch):
    """#1468: an explicit TORTOISE_EXTRACT_MODEL override keeps the bounded
    4000-token default (summary/construct posture, T13 #1272) — only the
    DEFAULT v2 adapter is uncapped."""
    from tortoise import sdk as sdk_module
    from tortoise.sdk import _V2SessionMock

    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-1468")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.setenv("TORTOISE_EXTRACT_MODEL", "deepseek/deepseek-v4-pro")

    captured = {}

    def _fake_model_adapter(model_id, max_tokens=4000, temperature=0.0):
        captured["model_id"] = model_id
        captured["max_tokens"] = max_tokens
        captured["temperature"] = temperature
        return _V2SessionMock()

    monkeypatch.setattr(sdk_module, "_model_adapter", _fake_model_adapter)

    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert captured["model_id"] == "deepseek/deepseek-v4-pro"
    assert captured["max_tokens"] == 4000, (
        "explicit TORTOISE_EXTRACT_MODEL override must keep the bounded default")
    assert res["extracted"] >= 1


# ── #1530 P2: provider routing through the capture path (E2E-8) ─────────────

_V2_EMBED_JSON = (
    "{\"entities\": [{\"name\": \"the strategy\", "
    "\"kind\": \"core:strategy\", \"lifecycle\": \"created\", "
    "\"supersedes\": null, \"note\": null}], "
    "\"events\": [{\"content\": \"we decided on the new strategy\", "
    "\"eventKind\": \"core:decision\", \"about_entities\": [\"the strategy\"]}], "
    "\"points\": [{\"content\": \"the new strategy is durable\", "
    "\"pointKind\": \"statement\", \"about_entities\": [\"the strategy\"]}], "
    "\"operators\": [], \"chain_notes\": [], \"link_before_create\": []}")


class _FakeLLMResp:
    """Deterministic offline LLM response, keyed on the system prompt like
    _V2SessionMock (S1 → narrative, S2/S4 → the embed JSON)."""
    def __init__(self, content: str):
        self._content = content

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": self._content}}],
                "usage": {}}


def _install_fake_provider(monkeypatch, requests_log):
    """Monkeypatch requests.Session.post with the _V2SessionMock response
    logic so the real adapters (OpenRouterModel / DeepSeekDirectModel) run
    fully offline; every request URL is appended to ``requests_log``."""
    import requests as _requests

    def _fake_post(self_or_url, url=None, **kwargs):
        requests_log.append(url)
        system = ((kwargs.get("json") or {}).get("messages") or [{}])[0].get("content", "")
        if "STORY SUMMARIZER" in system:
            content = "The session revealed a new strategy."
        else:
            content = _V2_EMBED_JSON
        return _FakeLLMResp(content)

    # Epic #1647 (PR #1684): the adapters call self._session.post
    # (requests.Session) — patching requests.post never intercepted, so
    # these tests made REAL network calls and 401'd/flaked without keys.
    monkeypatch.setattr(_requests.Session, "post", _fake_post)


def test_no_provider_keys_fixture_scrubs_every_ambient_key(
        no_provider_keys, monkeypatch):
    """#3695 regression pin: the hermeticity fixture must scrub EVERY key the
    gate stack reads, DERIVED rather than re-listed.

    Both drift directions are pinned, because the gate stack reads TWO
    registries that have already drifted apart once:

    * v2-side — ``model_adapters._PROVIDER_KEY_ENV`` carries VENICE_API_KEY
      (#1549), which re-opened the v2 inner gate on six tests green in CI and
      red on a venice-configured box (#3695/#5477).
    * lane-side — ``hosted_api._llm_provider_keys()`` (from
      ``ingest._PROVIDERS``) carries GEMINI_API_KEY, which builds an M2
      gemini extractor and so suppresses the ValueError these same tests
      expect (#3699).

    ANTHROPIC/MOONSHOT/ZAI are deliberately NOT scrubbed and need not be: no
    module under ``tortoise/`` reads them, and ``test_provider_availability``
    pins that a foreign key cannot open the gate.

    The pin is non-vacuous: the ambient keys that caused each class of red are
    shown to REALLY open their gate below, so a fixture that scrubbed nothing
    could not pass."""
    from tortoise.hosted_api import _llm_provider_keys
    from tortoise.model_adapters import (
        _PROVIDER_KEY_ENV,
        resolve_extractor_provider,
    )

    scrubbed = set(no_provider_keys)
    assert set(_PROVIDER_KEY_ENV.values()) <= scrubbed, \
        "a provider key the v2 resolver honours escaped the fixture scrub"
    assert set(_llm_provider_keys()) <= scrubbed, \
        "a lane-gate key escaped the fixture scrub"
    assert "VENICE_API_KEY" in scrubbed, \
        "the #1549 venice key is the one that reddened six tests (#3695)"
    assert "GEMINI_API_KEY" in scrubbed, \
        "the lane-side key that reddened the same tests (#3699)"
    assert resolve_extractor_provider() == (None, None)
    # non-vacuous, both directions: each ambient key alone opens its own gate
    monkeypatch.setenv("VENICE_API_KEY", "ambient-venice")
    assert resolve_extractor_provider() == ("venice", ["venice"])
    monkeypatch.delenv("VENICE_API_KEY")
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini")
    from tortoise.sdk import _session_llm_provider
    assert _session_llm_provider() == "gemini"


def test_capture_session_gate_match_openai_key_alone_rejected(
        sdk, monkeypatch, no_provider_keys):
    """#1530 gate match: OPENAI_API_KEY alone no longer opens the v2 inner
    gate — the adapter cannot consume it (the #1468 failure class). The gate
    raises ValueError naming the routing-usable keys.

    ``no_provider_keys`` is load-bearing (#3695/#5477): the resolver honours
    VENICE_API_KEY too, so without the scrub this test raises nothing at all
    on a venice-configured machine."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        sdk._capture_session([{"role": "user", "content": "x"},
                             {"role": "assistant", "content": "we decided"}])


def test_capture_session_gate_match_explicit_provider_with_wrong_key(sdk, monkeypatch):
    """D2 fail-closed: TORTOISE_EXTRACTOR_PROVIDER=deepseek-direct with only an
    OPENROUTER key → ValueError (explicit provider names a key that isn't set).
    P1 #1529: content must be non-blank — the whole-conversation blank gate
    precedes the v2 inner provider gate, so a below-floor transcript would
    short-circuit to the structured empty response instead of exercising the
    provider-mismatch fail-closed path."""
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-only")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "deepseek-direct")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        sdk._capture_session([{"role": "user",
                              "content": "we decided to ship serve first."}])


def test_capture_session_deepseek_direct_route_recorded(
        sdk, monkeypatch, no_provider_keys):
    """DEEPSEEK_API_KEY alone → the direct adapter is used; the response
    records the resolved route + provider (#1530 D8).

    Hermetic provider env (#3695/#5477): DEEPSEEK is the ONLY key present, so
    the resolved pool is RoutingModel(deepseek-direct) with no fallback.
    An ambient VENICE_API_KEY would add a second lane."""
    from tortoise.model_adapters import _reset_failover_cooldown
    _reset_failover_cooldown()
    requests_log = []
    _install_fake_provider(monkeypatch, requests_log)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert res["extraction_mode"] == "llm:deepseek-direct"
    assert res["extraction_provider"] == "deepseek-direct"
    assert res["extracted"] >= 1
    # every LLM call went to the DIRECT endpoint (no OR hop)
    assert requests_log
    assert all("api.deepseek.com" in u for u in requests_log)


def test_capture_session_venice_only_receipt_reports_extraction(
        sdk, monkeypatch, no_provider_keys):
    """#8133 Targets: a venice-only capture RECEIPT reports extraction, not
    ``no-provider``.

    The gate-level pin
    (``test_session_extraction_modes.test_a_venice_only_deployment_extracts``)
    proves the three readings agree — resolver, lane gate, session extractor.
    It does NOT prove the receipt the caller actually sees, and the receipt is
    the shape #8133 reported: on the pre-fix tree a venice-only capture stored
    its turns and answered ``extraction_mode: "no-provider"``. Those are two
    different surfaces: the door reads ``hosted_api._llm_provider_available()``
    while ``sdk.capture_session`` keys on ``extractor is None``, so a fix that
    opened one and not the other would pass the gate pin and still return the
    reported receipt.

    Hermetic provider env (``no_provider_keys`` — #3695/#5477): VENICE is the
    ONLY key present, which is the deployment shape #8133 is about. The fake
    provider records every request URL, so the receipt's route is confirmed on
    the wire, not just in the response dict.
    """
    from tortoise.model_adapters import _reset_failover_cooldown
    _reset_failover_cooldown()
    requests_log = []
    _install_fake_provider(monkeypatch, requests_log)
    monkeypatch.delenv("TORTOISE_EXTRACTOR_PROVIDER", raising=False)
    monkeypatch.setenv("VENICE_API_KEY", "vz-key")
    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert res["extraction_mode"] == "llm:venice", (
        "a venice-only capture reported "
        f"{res['extraction_mode']!r} — the #8133 receipt, blamed on a key the "
        "operator DID configure")
    assert res["extraction_provider"] == "venice"
    assert res["extracted"] >= 1
    # every LLM call went to venice (no fallback hop on a single-key box)
    assert requests_log
    assert all("api.venice.ai" in u for u in requests_log), requests_log


def test_capture_session_failover_records_fallback_route(
        sdk, monkeypatch, no_provider_keys):
    """E2E-8 failover variant: the primary (deepseek-direct) fails its first
    call with ConnectionError → the extraction succeeds via the OpenRouter
    fallback, the response records the fallback route, and the primary is
    never re-tried mid-extraction (D5 sticky, no flip-flop).

    ``no_provider_keys`` + exactly the two fake keys pin the pool to
    RoutingModel(deepseek-direct → openrouter). Without it an ambient
    VENICE_API_KEY makes the pool THREE providers, which switches the build to
    the venice-first RotatingModel and changes the recorded primary (#3695/
    #5477 — how this test reddened on a venice-configured box)."""
    import requests as _requests

    from tortoise.model_adapters import DeepSeekDirectModel, _reset_failover_cooldown

    _reset_failover_cooldown()
    requests_log = []
    _install_fake_provider(monkeypatch, requests_log)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    calls = {"ds": 0}
    orig = DeepSeekDirectModel.complete

    def _flaky_ds_complete(self, *, system, user, max_tokens: int | None = None):
        calls["ds"] += 1
        if calls["ds"] == 1:
            raise _requests.ConnectionError("simulated DS collapse (#1350)")
        return orig(self, system=system, user=user)

    monkeypatch.setattr(DeepSeekDirectModel, "complete", _flaky_ds_complete)

    res = sdk._capture_session([{"role": "user", "content": "x"},
                               {"role": "assistant", "content": "we decided"}])
    assert res["extraction_mode"] == "llm:openrouter", \
        "failover must record the fallback route on the wire"
    assert res["extraction_provider"] == "deepseek-direct", \
        "extraction_provider stays the configured primary"
    assert res["extracted"] >= 1
    assert calls["ds"] == 1, \
        "no flip-flop: the primary must never be re-tried after failover"
    # the rest of the extraction ran on OpenRouter
    assert any("openrouter.ai" in u for u in requests_log)


def test_capture_session_failover_meta_flags(sdk, monkeypatch, no_provider_keys):
    """The (extracted, meta) contract surfaces failover_used + errors through
    _extract_session_v2 (P1 consumes meta — shared contract, D8).

    Hermetic provider env via ``no_provider_keys`` (#3695/#5477): the two fake
    keys are the whole pool, so the primary is deepseek-direct."""
    import requests as _requests

    from tortoise.model_adapters import DeepSeekDirectModel, _reset_failover_cooldown

    _reset_failover_cooldown()
    requests_log = []
    _install_fake_provider(monkeypatch, requests_log)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    calls = {"ds": 0}
    orig = DeepSeekDirectModel.complete

    def _flaky_ds_complete(self, *, system, user, max_tokens: int | None = None):
        calls["ds"] += 1
        if calls["ds"] == 1:
            raise _requests.ConnectionError("simulated DS collapse (#1350)")
        return orig(self, system=system, user=user)

    monkeypatch.setattr(DeepSeekDirectModel, "complete", _flaky_ds_complete)

    extracted, meta = sdk._extract_session_v2(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}],
        session_id="s-meta", now="2026-08-20T00:00:00Z")
    assert meta["provider"] == "deepseek-direct"
    assert meta["route"] == "openrouter"
    assert meta["failover_used"] is True
    assert isinstance(meta["errors"], list)
    assert isinstance(meta["warnings"], list)
    assert len(extracted) >= 1


def test_capture_session_fatal_4xx_no_failover(sdk, monkeypatch, no_provider_keys):
    """E2E-8 fatal-4xx negative: the primary raises 401 → the extraction
    fails closed with NO fallback attempt (fatal is never failed over).

    Hermetic provider env via ``no_provider_keys`` (#3695/#5477) — the 401
    must be attributed to deepseek-direct, the primary this test configured."""
    import requests as _requests

    from tortoise.model_adapters import DeepSeekDirectModel, _reset_failover_cooldown

    _reset_failover_cooldown()
    requests_log = []
    _install_fake_provider(monkeypatch, requests_log)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    err = _requests.HTTPError("HTTP 401")
    err.response = type("R", (), {"status_code": 401})()

    def _fatal_ds_complete(self, *, system, user, max_tokens: int | None = None):
        raise err

    monkeypatch.setattr(DeepSeekDirectModel, "complete", _fatal_ds_complete)

    _, meta = sdk._extract_session_v2(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}],
        session_id="s-fatal", now="2026-08-20T00:00:00Z")
    assert meta["failover_used"] is False, "fatal 4xx must never fail over"
    assert meta["route"] == "deepseek-direct"
    assert meta["errors"], "the fatal 401 must be recorded in meta errors"
    # no OpenRouter call ever happened
    assert not any("openrouter.ai" in u for u in requests_log)


# ── #3699: the provider-routing env is PINNED, not inherited ──────────────
# The five tests above failed on a developer shell exporting
# TORTOISE_EXTRACTOR_PROVIDER / VENICE_API_KEY (measured: `5 failed` with
# `TORTOISE_EXTRACTOR_PROVIDER=openrouter VENICE_API_KEY=vz-ambient`), because
# their hand-listed delenv pair did not cover what
# model_adapters.resolve_extractor_provider() reads. The module-wide
# `_pinned_provider_routing_env` fixture closes that; these pin the closure.

def test_provider_routing_env_is_pinned_for_this_module():
    """The pin is in force for every test here, so an ambient routing value
    cannot decide a gate result. Reds on a hostile shell WITHOUT the fixture
    (the #3699 false-red class) — that is the point of the assertion."""
    residual = [n for n in provider_routing_env_names() if n in os.environ]
    assert not residual, (
        f"ambient provider-routing env leaked into this module: {residual} — "
        f"the #3699 pin (_pinned_provider_routing_env) must neutralize these")


def test_provider_routing_pin_covers_every_gate_input():
    """Drift guard: the pin is DERIVED, so it covers both routing gates'
    key sets — including VENICE_API_KEY, which the hosted availability set
    does not carry and the hand-lists therefore missed."""
    from tortoise.hosted_api import _LLM_PROVIDER_KEYS
    from tortoise.model_adapters import _PROVIDER_KEY_ENV

    pinned = set(provider_routing_env_names())
    assert set(_LLM_PROVIDER_KEYS) <= pinned, (
        "a hosted provider key env is not pinned — the broad availability "
        "gate could be opened by the ambient shell")
    assert set(_PROVIDER_KEY_ENV.values()) <= pinned, (
        "a v2 adapter key env is not pinned — resolve_extractor_provider() "
        "could route on the ambient shell")
    assert "TORTOISE_EXTRACTOR_PROVIDER" in pinned, (
        "the primary/fallback pool selector is not pinned — an ambient "
        "TORTOISE_EXTRACTOR_PROVIDER flips the primary (the measured #3699 red)")


def test_provider_routing_pin_is_load_bearing_against_a_hostile_shell(monkeypatch):
    """Non-vacuous proof that the pin — not luck about the shell — is what
    keeps the routing gate honest. Reproduces the measured #3699 mechanism:
    with the hostile ambient values in place `resolve_extractor_provider()`
    decides on THEM; after the pin it reports no routing-usable provider, which
    is what lets `test_capture_session_gate_match_openai_key_alone_rejected`
    observe the DEEPSEEK_API_KEY failure it is actually asserting on."""
    from tortoise.model_adapters import resolve_extractor_provider

    # the hostile ambient shell (measured reproduction)
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "openrouter")
    monkeypatch.setenv("VENICE_API_KEY", "vz-ambient")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError):
        resolve_extractor_provider()  # ambient value decides — the false red

    pin_provider_routing_env(monkeypatch)
    assert resolve_extractor_provider() == (None, None), (
        "after the pin the gate must see no routing-usable provider")


# ── P1 (#1529) fail-closed capture ────────────────────────────────────────
# Extraction errors surface (ok=False + errors on the response, mode="error"),
# extraction_mode is truthful ("llm:<route>" / "llm" on success, "empty" /
# "error" never claim success), an empty/blank conversation never ok=True and
# commits nothing, and E3's source_turn_id is never clobbered. Built on the
# P2 (#1530) live (extracted, meta) contract — meta carries errors/warnings/
# mode; P1 must not re-shape it (additive only).


class _FailingSessionExtractor:
    """Duck-typed M2 extractor whose run() raises — the dead-key / mid-run
    failure P1 must surface, not swallow (E2E-8 dead-key negative)."""
    version = "failing@0"

    def run(self, transcript, source_id, api):
        raise RuntimeError("provider returned 500")


class _PartialFailingSessionExtractor:
    """Emits ONE point then raises — the partial-emission case: extracted>0
    must never be read as success (ok is the signal)."""
    version = "partial@0"

    def run(self, transcript, source_id, api):
        api.add_point("decision: ship serve first", {"source": source_id})
        raise RuntimeError("provider rate limited mid-run")


class _EmptyOutputExtractor:
    """'Succeeds' but emits no points — the last silent extracted:0 window."""
    version = "empty-out@0"

    def run(self, transcript, source_id, api):
        pass


def _v2_out(payload=None, errors=(), warnings=()):
    """Shape-complete extractor_v2.extract_session_v2 output for seams."""
    return {"session_id": "sess_p1", "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": payload, "chain_notes": [], "link_before_create": [],
            "supersessions": [], "warnings": list(warnings),
            "minted_kinds": [], "stats": {}, "errors": list(errors)}


# ── v2 branch (DEFAULT — the issue's "_extract_session_v2 discards
#    out[errors]" checklist item) ────────────────────────────────────────

def test_extract_session_v2_consults_out_errors(sdk, monkeypatch):
    """P1: the v2 wrapper must surface extractor_v2 out['errors'] — a dead
    key yields meta mode='error' + errors, never a silent extracted:0 (E2E-8)."""
    import tortoise.extractor_v2 as ev2
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(errors=["RuntimeError: provider returned 500"]))
    extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "error"
    assert extracted == []
    assert any("provider returned 500" in e for e in meta["errors"])
    assert meta["warnings"] == [], "failure carries errors, never warnings"


def test_extract_session_v2_surfaces_warnings_and_zero_points(sdk, monkeypatch):
    """P1 (D6): completed-but-empty v2 output (payload None, no errors) is
    an additive warning, not a silent 0 and not a fake failure."""
    import tortoise.extractor_v2 as ev2
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out())
    extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "v2"
    assert extracted == []
    assert any("no points" in w for w in meta["warnings"])
    assert meta["errors"] == []


def test_extract_session_v2_passthroughs_source_turn_id(sdk, monkeypatch):
    """E3 passthrough (v2 carrier): payload points carrying E3's fields
    (source_turn_id, search_keys, when, quote — E3 #1535 landed them on the
    v2 payload) flow through `props` unchanged (whitelisted)."""
    import tortoise.extractor_v2 as ev2
    payload = {"session_id": "sess_p1", "story_arc": "", "entities": [],
               "points": [{"id": "p-v2-1", "content": "we decided X",
                           "pointKind": "statement", "source_turn_id": "t0",
                           "search_keys": ["decide x", "x decision"],
                           "when": "2026-08-20", "quote": "we decided X"}],
               "operators": [], "events": [], "supersessions": [],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    extracted, _meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert extracted, "payload point must land"
    props = extracted[0].get("props", {})
    assert props.get("source_turn_id") == "t0", extracted
    assert props.get("search_keys") == ["decide x", "x decision"], extracted
    assert props.get("when") == "2026-08-20", extracted
    assert props.get("quote") == "we decided X", extracted
    # whitelist discipline: internal payload fields must NOT leak into props
    assert not any(k in props for k in ("id", "content", "pointKind",
                                        "about_entities")), props


def test_extract_session_v2_counts_point_write_skips(sdk, monkeypatch):
    """P1: the v2 point-write loop's silent `except: pass` becomes counted —
    a point that fails to write surfaces as an additive warning + error, never
    an invisible partial write."""
    import tortoise.extractor_v2 as ev2
    payload = {"session_id": "sess_p1", "story_arc": "", "entities": [],
               "points": [{"id": "p-ok", "content": "we decided X",
                           "pointKind": "statement"},
                          {"id": "", "content": "no id -> skipped"},
                          {"id": "p-boom", "content": "we decided Y",
                           "pointKind": "statement"}],
               "operators": [], "events": [], "supersessions": [],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _real_create_point = sdk._create_point

    def _boom_point(*args, **kwargs):
        if (args and args[1] == "we decided Y") or kwargs.get("content") == "we decided Y":
            raise RuntimeError("point write failed")
        return _real_create_point(*args, **kwargs)

    monkeypatch.setattr(sdk, "_create_point", _boom_point)
    extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert extracted, "the successful point is reported"
    assert any("failed to write" in w or "skipped" in w for w in meta["warnings"]), meta
    assert meta["mode"] == "error", "a failed point write is a capture failure"


# ── #2552: payload operators with EVENT endpoints land at capture ──────


def test_extract_session_v2_wires_operator_to_event_endpoint(sdk, monkeypatch):
    """#2552: a payload operator whose endpoint is an extracted EVENT must
    reach the graph. Pre-fix the v2 capture seam created payload events under
    fresh ULID ids (dropping the content-addressed ``ev_<sha>`` id the payload
    and its operators reference) — create_operator's existence check then
    failed and EVERY event-endpoint operator was silently skipped (the
    apply_payload_operators "operator write skipped (inputs missing?)" log).
    The events loop now passes the payload id through the sanctioned
    ``_server_id`` channel (hosted §7 commit parity), so the operator edge
    lands on the node the payload names."""
    import tortoise.extractor_v2 as ev2
    from tortoise.extractor_v2 import _content_id

    ev_content = "the skew-tolerant lease grace period shipped to every region"
    eid = _content_id("ev", ev_content)  # exactly what execute_embed computes
    assert eid.startswith("ev_")
    pid = "pt-2552-ev-op"
    payload = {"session_id": "sess_p1", "story_arc": "", "entities": [],
               "points": [{"id": pid,
                           "content": "clock skew between regions can make "
                                       "lease expiry unsafe",
                           "pointKind": "statement"}],
               "events": [{"id": eid, "content": ev_content,
                           "eventKind": "core:occurrence"}],
               "operators": [{"src": pid, "dst": eid, "op_type": "IMPL",
                              "direction": "unidirectional"}],
               "supersessions": [], "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert not meta["errors"], meta
    assert not [w for w in meta["warnings"] if "event" in w.lower()], meta
    proj = sdk._get_proj()
    # 1) the Event node exists under its content-addressed payload id.
    ev_rows = proj.g.query(
        "MATCH (e:Event {id:$eid}) RETURN e.eventId",
        params={"eid": eid}).result_set
    assert ev_rows and ev_rows[0][0] == eid, ev_rows
    # 2) the IMPL operator node is wired onto that Event endpoint (the
    #    pre-fix behavior dropped this operator: the ev_ node did not exist).
    op_rows = proj.g.query(
        "MATCH (o:Point {is_operator:true, op_type:'IMPL'})"
        "-[:IMPL]->(e:Event {id:$eid}) RETURN count(o)",
        params={"eid": eid}).result_set
    assert op_rows and op_rows[0][0] == 1, op_rows


def test_extract_session_v2_blank_event_id_falls_back_to_content_addressing(
        sdk, monkeypatch):
    """#2552 P2 (review r1): a payload event with a blank/missing id must
    still be created under its content-derived ``ev_<sha>`` id — never a
    fresh ULID — or every operator referencing the content-addressed
    ``ev_<sha>`` endpoint drops again at commit (ULID would silently reopen
    the exact hole the content-addressed fix closed)."""
    import tortoise.extractor_v2 as ev2
    from tortoise.extractor_v2 import _content_id

    ev_content = "the fallback lease event carried no payload id at all"
    eid = _content_id("ev", ev_content)
    pid = "pt-2552-ev-blank"
    payload = {"session_id": "sess_p2", "story_arc": "", "entities": [],
               "points": [{"id": pid, "content": "lease expiry needs the "
                            "grace period", "pointKind": "statement"}],
               # id is BLANK — the seam must content-address it itself.
               "events": [{"id": "", "content": ev_content,
                           "eventKind": "core:occurrence"}],
               "operators": [{"src": pid, "dst": eid,
                              "op_type": "IMPL",
                              "direction": "unidirectional"}],
               "supersessions": [], "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p2", "2026-08-20T00:00:00+00:00")
    assert not meta["errors"], meta
    proj = sdk._get_proj()
    # the Event exists under the content-derived id (not a fresh ULID), and
    # the operator referencing it is wired — not dropped.
    ev_rows = proj.g.query(
        "MATCH (e:Event {id:$eid}) RETURN e.eventId",
        params={"eid": eid}).result_set
    assert ev_rows and ev_rows[0][0] == eid, ev_rows
    op_rows = proj.g.query(
        "MATCH (o:Point {is_operator:true, op_type:'IMPL'})"
        "-[:IMPL]->(e:Event {id:$eid}) RETURN count(o)",
        params={"eid": eid}).result_set
    assert op_rows and op_rows[0][0] == 1, op_rows

# ── #2164 Task 3: capture applies payload supersessions (shared
#    apply_supersessions helper — entity-level records fold Object.status
#    via ObjectSuperseded + the projection fold; pt_ records CORRECTS) ────


def test_extract_session_v2_folds_entity_supersession(sdk, monkeypatch):
    """#2164 (Task 3): a payload supersession record (entity ref) is APPLIED
    by capture — the superseded Object's status flips to 'superseded' with
    supersededBy set, via the ObjectSuperseded event + projection fold.
    Pre-fix capture IGNORED payload supersessions (Object A stayed 'live')."""
    import tortoise.extractor_v2 as ev2
    sdk.create_entity("object", "approach-A", objectKind="core:strategy")
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [{"name": "approach-B", "kind": "core:strategy"}],
               "points": [], "operators": [], "events": [],
               "supersessions": [{"superseded": "approach-A",
                                   "supersedes_by": "approach-B",
                                   "evidence": "entity lifecycle supersedes"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    rows = sdk._get_proj().g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status, o.supersededBy",
        params={"n": "approach-A"}).result_set
    assert rows and rows[0][0] == "superseded", rows
    assert rows[0][1] == "approach-B", rows
    assert meta["mode"] == "v2"
    assert meta["errors"] == [], meta


def test_extract_session_v2_supersession_meta_warnings(sdk, monkeypatch):
    """#2164 (Task 3): supersession records that cannot apply are additive
    meta WARNINGS — never errors and never a capture failure. An unresolved
    entity ref (no Object matches) and a dangling successor (supersedes_by
    absent from the payload entities and the graph) both surface by ref."""
    import tortoise.extractor_v2 as ev2

    # (a) unresolved superseded ref — no Object matches "ghost-A"
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [{"name": "approach-B", "kind": "core:strategy"}],
               "points": [], "operators": [], "events": [],
               "supersessions": [{"superseded": "ghost-A",
                                   "supersedes_by": "approach-B",
                                   "evidence": "lifecycle"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["errors"] == [], "unresolved ref is a warning, never an error"
    assert any("ghost-A" in w for w in meta["warnings"]), meta["warnings"]

    # (b) dangling successor — "ghost-B" is in neither the payload entities
    #     nor the graph. approach-A RESOLVES, but folding it would reference
    #     an invisible successor (recall_state excludes superseded Objects),
    #     so the record is skipped and the Object stays live.
    sdk.create_entity("object", "approach-A", objectKind="core:strategy")
    payload2 = {"session_id": "sess_p2", "story_arc": "",
                "entities": [], "points": [], "operators": [], "events": [],
                "supersessions": [{"superseded": "approach-A",
                                    "supersedes_by": "ghost-B",
                                    "evidence": "lifecycle"}],
                "client_commit_id": "ccid2"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload2))
    _extracted, meta2 = sdk._extract_session_v2(
        CONV, "sess_p2", "2026-08-20T00:00:00+00:00")
    assert meta2["errors"] == [], "dangling successor is a warning, never an error"
    assert any("ghost-B" in w for w in meta2["warnings"]), meta2["warnings"]
    rows = sdk._get_proj().g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status",
        params={"n": "approach-A"}).result_set
    # #9974 R1: no fold fired, so no status was written at all — an absent
    # status READS live via `live._terminal_excluded`, and `is None` is the
    # precise form (a fold would have stored `'superseded'`).
    assert rows and rows[0][0] is None, \
        (f"fold must never fire for a dangling successor: {rows!r}")


def test_extract_session_v2_over_cap_supersession_batch_warns_bounded(
        sdk, monkeypatch):
    """#5654: CAPTURE applies the raw extractor batch with NO Layer-1 gate
    (#2243 proposes a Layer-1 cap on the commit API's ``supersessions`` list —
    PR #5648, still open at this base — which would not cover the capture
    path anyway), so an over-cap batch reaches
    ``commit_ops.apply_supersessions``, whose fail-open loop emitted ONE warn
    PER RECORD. The per-record emission is
    now bounded (the first N, then ONE summary carrying the total) — an
    emission bound only: the batch below places records that MUST still be
    folded AFTER the warn budget is exhausted, so the loop is proven not to
    have become a write bound."""
    import tortoise.extractor_v2 as ev2

    # Hard-coded, deliberately NOT imported from commit_ops: an expected
    # value taken from the thing under test asserts nothing (#5654 brief).
    BOUND = 20
    OVER_CAP = 25

    # 25 records whose successor resolves nowhere — each warns exactly once
    # (the entity lane's dangling-successor skip) and is skipped fail-open.
    malformed = [
        {"superseded": f"ghost-ref-{i}",
         "supersedes_by": f"ghost-successor-{i}",
         "evidence": "malformed batch record"}
        for i in range(OVER_CAP)
    ]
    # 3 records that MUST still fold. The fold-order pre-pass keeps payload
    # order here (no chain edges among them), so these sort AFTER the
    # malformed block — they are only reached once the warn budget is spent.
    applied_pairs = []
    for k in range(3):
        target, successor = f"bulk-target-{k}", f"bulk-successor-{k}"
        sdk.create_entity("object", target, objectKind="core:strategy")
        sdk.create_entity("object", successor, objectKind="core:strategy")
        applied_pairs.append((target, successor))

    supersessions = malformed + [
        {"superseded": t, "supersedes_by": s, "evidence": "must still fold"}
        for t, s in applied_pairs
    ]
    payload = {"session_id": "sess_5654", "story_arc": "",
               "entities": [], "points": [], "operators": [], "events": [],
               "supersessions": supersessions,
               "client_commit_id": "ccid5654"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_5654", "2026-08-20T00:00:00+00:00")

    assert meta["errors"] == [], meta
    # (1) BOUNDED emission: one warn per malformed record would be 25; the
    # bound emits BOUND of them and adds exactly ONE summary warn.
    sup_warns = [w for w in meta["warnings"] if "supersession" in w]
    assert len(sup_warns) == BOUND + 1, (
        f"expected {BOUND} per-record warns + 1 summary, got "
        f"{len(sup_warns)}: {sup_warns!r}")
    assert len(sup_warns) < OVER_CAP, (
        "emission must stay below one-warn-per-record")
    # (2) the summary carries the batch size and the true warning total, so
    # the amplification is still observable even when it is not emitted.
    summary = sup_warns[-1]
    assert "supersession batch of" in summary, summary
    assert f"{len(supersessions)} record(s)" in summary, summary
    assert f"{OVER_CAP} per-record warning(s) raised" in summary, summary

    # (3) NO DATA LOSS: every foldable record still landed. These three are
    # the last records in fold order, i.e. processed after suppression — a
    # write bound would have dropped them.
    proj = sdk._get_proj()
    for target, successor in applied_pairs:
        rows = proj.g.query(
            "MATCH (o:Object {name:$n}) RETURN o.status, o.supersededBy",
            params={"n": target}).result_set
        assert rows and rows[0][0] == "superseded", (target, rows)
        assert rows[0][1] == successor, (target, rows)


# ── #2164 Task 4: pt_ capture routing + terminal guard + unresolved-ref
#    meta warnings (indicators 3 + 4) — end-to-end through
#    _extract_session_v2 (each test fails if the helper's pt_ branch were
#    removed; the records would never reach supersede()/CORRECTS) ────────

def _capture_pt_id(content: str) -> str:
    """Content-addressed capture point id (extractor_v2._content_id parity:
    pt_<sha256[:62]> — E5 #1537 emits supersession refs in this format)."""
    from tortoise.ids import content_hash
    return f"pt_{content_hash(content)[:62]}"


def test_extract_session_v2_routes_pt_supersession_to_supersede(sdk, monkeypatch):
    """#2164 (Task 4): a pt_ supersession record on the capture payload
    routes to the shared helper's CORRECTS branch — (new)-[:CORRECTS]->(old)
    with the old point terminal (status='superseded' + outdated=True), meta
    mode 'v2', no errors. The successor point rides payload.points (written
    by the points loop) exactly as extractor_v2 emits it (E5 #1537); the
    OLD point is a prior session's live statement point."""
    import tortoise.extractor_v2 as ev2

    old = _capture_pt_id("the gym moved from 6pm to 5pm")
    new = _capture_pt_id("the gym session is now at 5pm")
    sdk._create_point("statement", "the gym moved from 6pm to 5pm",
                     id=old, status="live")
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [], "events": [], "operators": [],
               "points": [{"id": new, "content": "the gym session is now at 5pm",
                            "pointKind": "statement"}],
               "supersessions": [{"superseded": old, "supersedes_by": new,
                                   "evidence": "fact-value contradiction"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (n:Point {id:$new})-[:CORRECTS]->(o:Point {id:$old}) "
        "RETURN o.status, o.outdated",
        params={"new": new, "old": old}).result_set
    assert rows, "CORRECTS edge missing — pt_ record never reached supersede()"
    status, outdated = rows[0]
    assert status == "superseded", rows
    assert outdated is True, rows
    assert meta["mode"] == "v2"
    assert meta["errors"] == [], meta


def test_extract_session_v2_terminal_old_is_silent_noop(sdk, monkeypatch):
    """#2164 (Task 4): re-ingesting a pt_ supersession record whose OLD
    point is ALREADY terminal is an idempotent silent no-op — no raise, no
    NEW meta warning naming the ref (the helper's terminal probe pre-empts
    supersede_point's raise — sdk.supersede_point rejects terminal olds),
    and no duplicate CORRECTS edge."""
    import tortoise.extractor_v2 as ev2

    old = _capture_pt_id("the gym moved from 6pm to 5pm")
    new = _capture_pt_id("the gym session is now at 5pm")
    sdk._create_point("statement", "the gym moved from 6pm to 5pm",
                     id=old, status="live")
    sdk._create_point("statement", "the gym session is now at 5pm",
                     id=new, status="draft")
    sdk.supersede_knowledge(old, new)  # first application — old now terminal
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [], "events": [], "operators": [],
               "points": [],
               "supersessions": [{"superseded": old, "supersedes_by": new,
                                   "evidence": "fact-value contradiction"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["errors"] == [], meta
    assert not any(old in w for w in meta["warnings"]), meta["warnings"]
    n = sdk._get_proj().g.query(
        "MATCH (n:Point)-[:CORRECTS]->(o:Point {id:$old}) RETURN count(n)",
        params={"old": old}).result_set[0][0]
    assert n == 1, f"re-ingest must be idempotent: {n} CORRECTS edges"


def test_extract_session_v2_draft_old_point_supersedeable(sdk, monkeypatch):
    """#2164 (Task 4): a capture-DRAFT old point (the points loop writes
    status='draft') CAN be superseded by a later session's E5 record — the
    supersede guard rejects only retracted/superseded/archived, so draft is
    not terminal. Pins that a session-N draft is correctable by session-N+1."""
    import tortoise.extractor_v2 as ev2

    old = _capture_pt_id("deploy target is serve --http")
    new = _capture_pt_id("deploy target is serve --https")
    sdk._create_point("statement", "deploy target is serve --http",
                     id=old, status="draft")
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [], "events": [], "operators": [],
               "points": [{"id": new, "content": "deploy target is serve --https",
                            "pointKind": "statement"}],
               "supersessions": [{"superseded": old, "supersedes_by": new,
                                   "evidence": "fact-value contradiction"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$new})-[:CORRECTS]->(o:Point {id:$old}) "
        "RETURN o.status",
        params={"new": new, "old": old}).result_set
    assert rows, ("draft old point must be supersedeable — CORRECTS edge "
                  "missing")
    assert rows[0][0] == "superseded", rows
    assert meta["errors"] == [], meta


def test_extract_session_v2_pt_ref_meta_warnings(sdk, monkeypatch):
    """#2164 (Task 4, indicator 4): the pt_ branch's fail-open skips surface
    as meta WARNINGS with the specific cause — never an error, never a
    silent drop. (a) unresolved pt_ ref (old point absent → 'not found');
    (b) dangling successor (new point absent → supersede()'s No point guard
    is caught + warned, and the old point is NOT terminalized — a CORRECTS
    edge to a nonexistent point would be dangling)."""
    import tortoise.extractor_v2 as ev2

    # (a) unresolved OLD ref — the successor IS written by the points loop
    ghost_old = _capture_pt_id("ghost old point never captured")
    new = _capture_pt_id("the successor that does exist")
    payload = {"session_id": "sess_p1", "story_arc": "",
               "entities": [], "events": [], "operators": [],
               "points": [{"id": new, "content": "the successor that does exist",
                            "pointKind": "statement"}],
               "supersessions": [{"superseded": ghost_old,
                                   "supersedes_by": new,
                                   "evidence": "lifecycle"}],
               "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    _extracted, meta = sdk._extract_session_v2(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["errors"] == [], \
        "unresolved pt_ ref is a warning, never an error"
    assert any(ghost_old in w and "not found" in w
               for w in meta["warnings"]), meta["warnings"]
    n = sdk._get_proj().g.query(
        "MATCH (:Point)-[:CORRECTS]->() RETURN count(*)").result_set[0][0]
    assert n == 0, f"no CORRECTS may fire for an unresolved ref: {n}"

    # (b) dangling successor — the OLD point exists + is live, the new does
    #     not. The helper probes both endpoints but supersede()'s own
    #     missing-new guard raises BEFORE any mutation — the raise is caught
    #     and warned; the old point must stay live (never terminalized onto
    #     a phantom).
    old = _capture_pt_id("the point that gets corrected")
    ghost_new = _capture_pt_id("ghost successor never written")
    sdk._create_point("statement", "the point that gets corrected",
                     id=old, status="live")
    payload2 = {"session_id": "sess_p2", "story_arc": "",
                "entities": [], "events": [], "operators": [],
                "points": [],
                "supersessions": [{"superseded": old,
                                    "supersedes_by": ghost_new,
                                    "evidence": "lifecycle"}],
                "client_commit_id": "ccid2"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload2))
    _extracted, meta2 = sdk._extract_session_v2(
        CONV, "sess_p2", "2026-08-20T00:00:00+00:00")
    assert meta2["errors"] == [], \
        "dangling pt_ successor is a warning, never an error"
    assert any(ghost_new in w and "failed" in w
               for w in meta2["warnings"]), meta2["warnings"]
    rows = sdk._get_proj().g.query(
        "MATCH (o:Point {id:$old}) RETURN o.status",
        params={"old": old}).result_set
    assert rows and rows[0][0] == "live", \
        ("old point must stay live — a CORRECTS edge to a nonexistent "
         f"successor would be dangling: {rows!r}")  # :Point keeps its seed


def test_apply_supersessions_legacy_idless_object_is_refused_not_folded(sdk):
    """#3590: an id-less Object is UNADDRESSABLE — the supersession is
    REFUSED (recorded + warned), never folded and never journaled.

    #2164 review (P2-1) once made this path fold: it SYNTHESIZED the canonical
    name-derived id (``obj-<sha26(name)>``) so the journal carried "a real,
    auditable id" for a raw-Cypher-created node. #3590 deleted that derivation
    (``docs/architecture/identity-decision.md`` — identity is the MINTED id,
    never a function of the name), so there is no id to address or journal and
    ``commit_ops.apply_supersessions`` refuses the record instead of inventing
    one. This pin replaces the pre-#3590 pin
    ``test_apply_supersessions_legacy_idless_object_journaled_and_folded``,
    which asserted the synthesized-id fold and was left stale by that change
    (it went RED on CI jobs `test-slow (e)` / `ci-introduced-failure` at
    ``9e18023da01f``).

    ⛔ Why the refusal, and not a journal-less fold: #3590's recorded scope —
    *"No migration / no backfill … Nothing to preserve — start fresh"* —
    licenses dropping the pre-#3590 record, but a fold that cannot be
    JOURNALED is not representable at all: writing ``status``/``supersededBy``
    with no ``ObjectSuperseded`` line would put live state on the graph that a
    wipe+rebuild cannot restore — the M2 provenance gap that opened #2164 in
    the first place. So the refusal is the coherent choice, and what this pin
    forbids is the SILENT version of it.
    """
    from tortoise.commit_ops import apply_supersessions
    from tortoise.entity_identity import clear_non_folded_entries, non_folded_entries

    # process-level record: clear it so the assertion below cannot pass on a
    # neighbouring test's entry (non-vacuity).
    clear_non_folded_entries()
    proj = sdk._get_proj()
    # successor must be visible (the payload-entities equivalent)
    sdk.create_entity("object", "successor-B", objectKind="core:strategy")
    # raw legacy Object — NO id property at all
    proj.g.query("CREATE (o:Object {name:'legacy-X', status:'live'})")
    # premise asserted BEFORE the conclusion: the fixture really is id-less,
    # so a refusal-free pass cannot be mistaken for a fold.
    rows = proj.g.query(
        "MATCH (o:Object {name:'legacy-X'}) RETURN o.id, o.status",
    ).result_set
    assert rows and rows[0][0] is None, f"fixture must be id-less: {rows!r}"

    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "legacy-X", "supersedes_by": "successor-B",
          "evidence": "legacy lifecycle"}],
        session_id="sess_legacy", warn=warns.append)
    assert applied == 0, \
        "an id-less target has no id to address — the record is refused"
    # NOTE (#9974 R1 review P2-2): this fixture raw-writes `status:'live'`, so the
    # literal is the honest expectation here — a lenient `or "live"` would stop
    # discriminating the value this leg asserts about.
    assert _entity_fold_state(proj, "legacy-X") == ("live", None), \
        ("the target must be left untouched: a fold with no journal line is "
         "not restorable by a rebuild")
    assert _object_superseded_events(proj) == 0, \
        "nothing may be journaled — least of all under a synthesized id"
    assert len(warns) == 1 and "id-less" in warns[0] \
        and "#3590" in warns[0], warns
    # The RECORD is the non-folded entry (a refusal is an assertion, not a log
    # line) — shape and counted carrier both named.
    entries = [e for e in non_folded_entries() if e.name == "legacy-X"]
    assert [(e.label, e.shape, e.candidate_ids) for e in entries] == [
        ("Object", "unaddressable-name", ("<id-less>",))], entries


def test_apply_supersessions_legacy_idless_object_writes_no_jsonl_line(tmp_path):
    """#3590 (JSONL half of #2164's M2 gap): the id-less refusal writes NO
    journal line — and the log is proven LIVE in the same test.

    #2164 review (P2-1, JSONL half) pinned the synthesized-id emission into the
    JSONL rebuild log (#548). With the synthesis gone there is no id to emit,
    so the contract inverts: an id-less target leaves NO ``ObjectSuperseded``
    line. A bare "the log contains none" assertion is vacuous — an SDK built
    without ``event_log_path``, a closed log, or a broken emit would satisfy it
    — so the same log is bracket-proven by a CANONICAL-id supersession:
    nothing for the id-less target, then exactly one line for the canonical
    one, with its own id/name/supersedes_by.

    This pin replaces ``test_apply_supersessions_legacy_idless_object_reaches_jsonl``
    (the pre-#3590 JSONL exerciser named in ``docs/event-catalog.md``), which
    asserted the synthesized id and was left stale by #3590.
    """
    from _node_ids import node_id

    from tortoise.commit_ops import apply_supersessions

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "tlegacy.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        proj = sdk._get_proj()
        sdk.create_entity("object", "successor-C", objectKind="core:strategy")
        # raw legacy Object — NO id property at all
        proj.g.query("CREATE (o:Object {name:'legacy-Y', status:'live'})")

        def _superseded_lines():
            log = (events / "events.jsonl").read_text(
                encoding="utf-8").splitlines()
            # PARSED, never text-matched. #11821 P0 made `EventLog.append`
            # COMPACT, so `'"type": "ObjectSuperseded"' in ln` matched nothing:
            # the negative half (`== []`) then passed VACUOUSLY and the positive
            # control (`len(lines) == 1`) redded. JSON whitespace is
            # insignificant; the envelope type is read off the decoded object.
            return [rec for rec in (json.loads(ln) for ln in log if ln.strip())
                    if rec.get("type") == "ObjectSuperseded"]

        applied = apply_supersessions(
            proj, sdk,
            [{"superseded": "legacy-Y", "supersedes_by": "successor-C",
              "evidence": "legacy lifecycle"}],
            session_id="sess_legacy2")
        assert applied == 0, "an id-less target is refused, not folded"
        assert _superseded_lines() == [], (
            "an id-less target has no id to journal — no line may be written")

        # ── positive control: the SAME log, a canonical-id target ──────────
        sdk.create_entity("object", "canonical-Z", objectKind="core:strategy")
        applied2 = apply_supersessions(
            proj, sdk,
            [{"superseded": "canonical-Z", "supersedes_by": "successor-C",
              "evidence": "canonical lifecycle"}],
            session_id="sess_canon")
        assert applied2 == 1, "a canonical-id target must still fold"
        lines = _superseded_lines()
        assert len(lines) == 1, f"exactly one line, for the canonical target: {lines}"
        assert lines[0]["id"] == node_id(proj, "Object", "canonical-Z"), lines
        assert lines[0]["name"] == "canonical-Z", lines
        assert lines[0]["supersedes_by"] == "successor-C", lines
    finally:
        sdk.close()


def test_apply_supersessions_prefers_id_match_over_same_string_name(sdk):
    """#2164 review (P2-2): when a supersession ref matches an Object BY ID
    and ALSO a DIFFERENT Object BY NAME (a legacy no-id Object whose name
    happens to equal another Object's id), the selection must deterministi-
    cally prefer the id-match row. Pre-fix rows[0] was backend-order-depen-
    dent — the OR probe returned both rows and FalkorDB's unordered result
    picked either, so the fold target (and the status flip) was a coin flip."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "successor-Z", objectKind="core:strategy")
    # canonical Object B — its id is the ref
    sdk.create_entity("object", "approach-B", objectKind="core:strategy")
    rows = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "approach-B"}).result_set
    oid = rows[0][0]
    # legacy no-id Object whose NAME equals B's id → both probe clauses hit
    proj.g.query(
        "CREATE (o:Object {name:$n, status:'live'})", params={"n": oid})
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": oid, "supersedes_by": "successor-Z",
          "evidence": "id-vs-name ambiguity"}],
        session_id="sess_p22")
    assert applied == 1, "the id-match row must win deterministically"
    # B (matched by id) is the fold target — superseded
    b = proj.g.query(
        "MATCH (o:Object {id:$id}) RETURN o.status, o.supersededBy",
        params={"id": oid}).result_set
    assert b and b[0][0] == "superseded", f"id-match Object not folded: {b!r}"
    assert b[0][1] == "successor-Z", b
    # the same-string NAME match must NOT be the one folded
    n = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status",
        params={"n": oid}).result_set
    # The fixture writes this carrier with an explicit `status:'live'`, so the
    # literal is honest here (a fold would store `'superseded'`).
    assert n and n[0][0] == "live", \
        f"name-match Object wrongly folded instead of the id match: {n!r}"


# ── #2164 Task 7: indicator 5 (helper-routed) — the shared helper's OWN
#    terminal rules for OUT-OF-BAND records (journal replay, hosted §6b
#    reconcile re-runs, direct calls). Real capture can never reach these
#    branches: S3's terminal exclusion kills record formation at the SOURCE
#    (pinned by test_chain_pin_and_no_double_fold in
#    tests/test_capture_session_supersession_e2e.py — re-capture is
#    byte-unchanged). These tests pin the helper's defense-in-depth for
#    records that arrive WITHOUT a capture: same successor → silent dedup;
#    divergent successor → warn + keep-first (never blind-overwrite). ──────

def _entity_fold_state(proj, name: str) -> tuple | None:
    """(status, supersededBy) of one Object — None when absent."""
    rows = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status, o.supersededBy",
        params={"n": name}).result_set
    return tuple(rows[0]) if rows else None


def _object_superseded_events(proj) -> int:
    """ObjectSuperseded events journaled to the :GraphEvent store."""
    rows = proj.g.query(
        "MATCH (e:GraphEvent {type:'ObjectSuperseded'}) RETURN count(e)",
    ).result_set
    return int(rows[0][0])


def test_apply_supersessions_same_payload_idempotent(sdk):
    """#2164 (Task 7, indicator 5 — helper-routed idempotency): calling the
    shared helper with the SAME supersession record twice — records arriving
    OUT-OF-BAND (journal replay, hosted §6b reconcile re-runs, direct calls)
    — is idempotent at the helper's OWN layer. First call folds Object A
    (status='superseded', supersededBy='successor-B', applied=1, ONE
    ObjectSuperseded event); the SECOND call is a SILENT no-op (applied=0 —
    the same-successor terminal branch: A's supersededBy already equals the
    record's successor): no second fold, no second journal line, NO new
    warning. This branch can never fire through real capture (S3 excludes
    terminal Objects, so record formation dies at the source — see
    test_chain_pin_and_no_double_fold in
    tests/test_capture_session_supersession_e2e.py for the source-side
    pin); this test pins the helper's own defense-in-depth for the
    out-of-band path.

    Absorbents (the full dedup stack, capture→commit): (1) reconcile-merge
    delta-0 — a re-reconcile whose payload has no diff produces no
    supersession records; (2) the S3 terminal probe — a folded Object stops
    resolving, so record formation dies at the source; (3) the helper's
    terminal rules — pt_ records hit the terminal probe, entity records hit
    this same-successor silent no-op; (4) the live-path CAS fold
    (_fold_object_superseded: a terminal re-apply returns (0, 1) — the
    first-fold stamps are never re-SET; the LOSING concurrent line stays
    journaled and warns "lost a concurrent race"); (5) benign duplicate
    journals — a replay re-emits the same event and the projection fold
    converges. Hosted capture writes NO CommitRecord, so there is no
    client_commit_id dedup between capture and commit (the commit-id key is
    a commit-endpoint absorbent only); dedup between capture and re-capture
    rides absorbents (1)-(5), never a commit-id key."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "approach-A", objectKind="core:strategy")
    sdk.create_entity("object", "successor-B", objectKind="core:strategy")
    record = [{"superseded": "approach-A", "supersedes_by": "successor-B",
               "evidence": "entity lifecycle supersedes"}]
    warns: list[str] = []

    applied = apply_supersessions(proj, sdk, record, session_id="sess_idem",
                                  warn=warns.append)
    assert applied == 1, "first application must fold"
    assert warns == [], f"fold is clean — no warnings: {warns}"
    state = _entity_fold_state(proj, "approach-A")
    assert state == ("superseded", "successor-B"), state
    assert _object_superseded_events(proj) == 1, "exactly one journal line"

    # Re-apply the SAME record — same successor already folded → silent dedup
    applied2 = apply_supersessions(proj, sdk, record, session_id="sess_idem",
                                   warn=warns.append)
    assert applied2 == 0, \
        "same-successor re-apply must be a silent dedup no-op, not a re-fold"
    assert warns == [], f"dedup must be silent — got a warning: {warns}"
    assert _entity_fold_state(proj, "approach-A") == ("superseded",
                                                       "successor-B")
    assert _object_superseded_events(proj) == 1, \
        "no second ObjectSuperseded journal for a re-applied record"


def test_apply_supersessions_divergent_successor_keeps_first(sdk):
    """#2164 (Task 7, helper-routed conflict): a supersession record whose
    successor DIVERGES from an already-folded one (Object A already
    superseded by B; a later out-of-band record claims A→C) is REJECTED
    keep-first — A stays supersededBy='successor-B', the C claim is never
    folded in (applied=0, no second journal, successor-C stays live), and
    the rejection is a LOUD warning naming the ref, the kept successor, and
    the rejected one. hosted §6b migrated onto the helper in #2193 — this
    is now the ONE discipline; the helper-routed keep-first is the one
    consumer discipline
    that never blind-overwrites; a capture CAN trip it — the extractor's
    S3 search_graph calls tortoise_fts_query(entity_type='object',
    include_terminal=True), which keeps terminal Objects visible to that
    PRIOR/resolution leg (#3301 widened the default exclusion on the four
    search legs; this leg opts back in), so overlapping capture re-derives a
    supersession against a target session 1 already folded — this
    keep-first branch is the idempotency mechanism for that path."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "approach-A", objectKind="core:strategy")
    sdk.create_entity("object", "successor-B", objectKind="core:strategy")
    sdk.create_entity("object", "successor-C", objectKind="core:strategy")
    first = [{"superseded": "approach-A", "supersedes_by": "successor-B",
              "evidence": "lifecycle"}]
    conflict = [{"superseded": "approach-A", "supersedes_by": "successor-C",
                 "evidence": "lifecycle"}]
    warns: list[str] = []

    applied = apply_supersessions(proj, sdk, first, session_id="sess_keep1",
                                  warn=warns.append)
    assert applied == 1, "first fold must apply"
    assert warns == [], f"first fold is clean: {warns}"

    # Divergent successor → keep-first: A stays supersededBy B
    applied2 = apply_supersessions(proj, sdk, conflict,
                                   session_id="sess_keep2",
                                   warn=warns.append)
    assert applied2 == 0, \
        "divergent successor must be rejected, never blind-folded"
    state = _entity_fold_state(proj, "approach-A")
    assert state == ("superseded", "successor-B"), \
        f"keep-first violated — A's fold was overwritten: {state!r}"
    # the warning names the conflict: the ref, the KEPT successor, the
    # rejected one, and the keep-first rule (assert substrings, per the
    # actual warn text in commit_ops.apply_supersessions)
    joined = " | ".join(warns)
    assert "approach-A" in joined, f"warning must name the ref: {joined}"
    assert "successor-B" in joined, \
        f"warning must name the kept successor: {joined}"
    assert "successor-C" in joined, \
        f"warning must name the rejected successor: {joined}"
    assert "keep-first" in joined, f"warning must cite keep-first: {joined}"
    # nothing folded for C: no second journal, successor-C stays live
    assert _object_superseded_events(proj) == 1, \
        "rejected conflict must not journal a second event"
    c_state = _entity_fold_state(proj, "successor-C")
    # #9974 R1: STRICT — `(x or "live") == "live"` passes under the very
    # defect this PR removes (a re-fabricated birth stores `'live'`); the
    # absent birth is `None`, and a fold would store `'superseded'`.
    assert c_state is not None and c_state[0] is None, c_state
    assert c_state[1] is None, f"successor-C must never be folded: {c_state}"


def test_apply_supersessions_long_successor_dedup_and_legacy_prefix(sdk):
    """#5370 (indicators 3+4): the fold stores the FULL successor name, and
    the dedup/keep-first compare accepts EITHER the full name (rows folded
    after the fix) or its 200-char prefix (rows folded before it).

      * a same-successor re-ingest on the NEW (full) stored form is a SILENT
        dedup — no spurious divergence;
      * a LEGACY row (the old 200-char prefix) re-ingested with the full name
        is still an idempotent dedup (applied=0, stored value kept) — never a
        keep-first "conflict" — with the loud unverified-identity warning the
        #2164 round-2 review added;
      * a genuinely DIVERGENT successor is still keep-first (applied=0, stored
        value untouched, loud conflict warning).
    """
    from tortoise.commit_ops import apply_supersessions

    long_name = "gh-issue-title-" + ("y" * 240)
    other_name = "other-title-" + ("z" * 240)
    assert len(long_name) > 200 and len(other_name) > 200
    proj = sdk._get_proj()
    sdk.create_entity("object", "long-target")
    sdk.create_entity("object", long_name)
    sdk.create_entity("object", other_name)
    record = [{"superseded": "long-target", "supersedes_by": long_name,
               "evidence": "#5370"}]
    warns: list[str] = []

    applied = apply_supersessions(proj, sdk, record, session_id="s5370_a",
                                  warn=warns.append)
    assert applied == 1 and warns == [], (applied, warns)
    assert _entity_fold_state(proj, "long-target") == (
        "superseded", long_name), _entity_fold_state(proj, "long-target")

    # (1) NEW full form: same-successor re-ingest → SILENT dedup.
    applied2 = apply_supersessions(proj, sdk, record, session_id="s5370_b",
                                   warn=warns.append)
    assert applied2 == 0, "same successor must dedup, not re-fold"
    assert warns == [], f"full-form dedup must be silent: {warns}"
    assert _object_superseded_events(proj) == 1

    # (2) LEGACY row (pre-#5370 200-char prefix): a full-name re-ingest still
    #     dedups — never a keep-first conflict — and says so loudly.
    proj.g.query("MATCH (o:Object {name:'long-target'}) "
                 "SET o.supersededBy=$p", params={"p": long_name[:200]})
    applied3 = apply_supersessions(proj, sdk, record, session_id="s5370_c",
                                   warn=warns.append)
    assert applied3 == 0, "legacy prefix must dedup, not re-fold"
    assert len(warns) == 1, warns
    # Round 3: the warning deliberately does NOT claim the stored value is a
    # "legacy fold" — the same arithmetic is reached by a POST-#5370 row whose
    # successor name is exactly 200 chars (a genuine full name). Pin the
    # neutral wording, not a legacy claim.
    assert "identity beyond that prefix is not verified" in warns[0], warns
    assert "legacy" not in warns[0], \
        f"the warning must not blame a legacy fold: {warns}"
    assert "conflict with" not in warns[0], \
        f"legacy dedup must not read as a divergence: {warns}"
    assert _entity_fold_state(proj, "long-target") == (
        "superseded", long_name[:200])
    assert _object_superseded_events(proj) == 1

    # (3) genuinely DIVERGENT successor → keep-first + loud conflict warning.
    divergent = [{"superseded": "long-target", "supersedes_by": other_name,
                  "evidence": "#5370"}]
    applied4 = apply_supersessions(proj, sdk, divergent, session_id="s5370_d",
                                   warn=warns.append)
    assert applied4 == 0, "divergent successor must never blind-overwrite"
    assert _entity_fold_state(proj, "long-target") == (
        "superseded", long_name[:200])
    assert "keep-first" in warns[-1], warns
    assert _object_superseded_events(proj) == 1


def test_apply_supersessions_chain_converges_both_orders(sdk):
    """#2249 (O3): a same-payload chain (approach-A → approach-B →
    approach-C) must converge to the IDENTICAL end state whether emitted in
    fold order [A→B, B→C] or reverse order [B→C, A→B]. End state is
    PAYLOAD-LITERAL: A.supersededBy='approach-B' (NOT 'approach-C' — each
    event folds its own target; rebuild replays per-event), B.supersededBy=
    'approach-C', C live. Pre-fix the reverse arm gate-skipped A→B (its
    successor B was terminalized by B→C earlier in the payload) leaving A
    LIVE with its A→B fold unjournaled — the order-sensitive divergence.
    Both arms run on fresh objects (per-arm prefixes) and must produce
    byte-identical fold states + applied counts + journal sets."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()

    def _run(prefix: str, records: list[dict]) -> list[str]:
        for n in ("-A", "-B", "-C"):
            sdk.create_entity("object", prefix + n,
                              objectKind="core:strategy")
        warns: list[str] = []
        applied = apply_supersessions(proj, sdk, records,
                                      session_id="sess_chain_" + prefix,
                                      warn=warns.append)
        assert applied == 2, \
            f"[{prefix}] both folds must land: {warns}"
        assert warns == [], \
            f"[{prefix}] no skip warnings on a converging chain: {warns}"
        return warns

    fold_records = [
        {"superseded": "fold-A", "supersedes_by": "fold-B",
         "evidence": "b replaces a"},
        {"superseded": "fold-B", "supersedes_by": "fold-C",
         "evidence": "c replaces b"},
    ]
    reverse_records = [
        {"superseded": "rev-B", "supersedes_by": "rev-C",
         "evidence": "c replaces b"},
        {"superseded": "rev-A", "supersedes_by": "rev-B",
         "evidence": "b replaces a"},
    ]
    _run("fold", fold_records)
    _run("rev", reverse_records)
    for prefix in ("fold", "rev"):
        a = _entity_fold_state(proj, prefix + "-A")
        b = _entity_fold_state(proj, prefix + "-B")
        c = _entity_fold_state(proj, prefix + "-C")
        assert a == ("superseded", prefix + "-B"), \
            f"[{prefix}] payload-literal A.supersededBy=B: {a}"
        assert b == ("superseded", prefix + "-C"), \
            f"[{prefix}] B.supersededBy=C: {b}"
        assert c is not None and c[0] is None \
            and c[1] is None, f"[{prefix}] C must stay live: {c}"
    # journal parity: both arms journaled exactly one ObjectSuperseded per
    # fold (fold-A/rev-A then fold-B/rev-B — no skip line for either).
    assert _object_superseded_events(proj) == 4, \
        "2 folds × 2 arms — one journal line per fold"
    # journal seq order follows FOLD order in the reverse arm (A→B emitted
    # BEFORE B→C) — fold-order emission, not payload order.
    rows = proj.g.query(
        "MATCH (e:GraphEvent {type:'ObjectSuperseded'}) "
        "RETURN e.payload ORDER BY e.seq",
    ).result_set
    names = [json.loads(r[0])["name"] for r in rows]
    assert names == ["fold-A", "fold-B", "rev-A", "rev-B"], names


def test_apply_supersessions_chain_three_link_reverse(sdk):
    """#2249: three-link reverse emission [C→D, B→C, A→B] must land all
    three folds (applied=3), payload-literal: A.sb=B, B.sb=C, C.sb=D, D
    live. PRE-FIX trace (payload order): C→D folds C (C.sb=D); B→C's
    successor C is now terminal → visible-successor gate skips (B stays
    live); A→B folds onto the still-live B (A.sb=B) → applied=2 with A
    folded, B live, C.sb=D — the chain head isn't the loser here, the
    MIDDLE link B→C is (B never folds). POST-FIX the dependency sort folds
    [A→B, B→C, C→D] and all three land."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    for n in ("t3-A", "t3-B", "t3-C", "t3-D"):
        sdk.create_entity("object", n, objectKind="core:strategy")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "t3-C", "supersedes_by": "t3-D",
          "evidence": "d replaces c"},
         {"superseded": "t3-B", "supersedes_by": "t3-C",
          "evidence": "c replaces b"},
         {"superseded": "t3-A", "supersedes_by": "t3-B",
          "evidence": "b replaces a"}],
        session_id="sess_t3", warn=warns.append)
    assert applied == 3, f"all three folds must land: {warns}"
    assert warns == [], f"no skip warnings: {warns}"
    assert _entity_fold_state(proj, "t3-A") == ("superseded", "t3-B")
    assert _entity_fold_state(proj, "t3-B") == ("superseded", "t3-C")
    assert _entity_fold_state(proj, "t3-C") == ("superseded", "t3-D")
    d = _entity_fold_state(proj, "t3-D")
    assert d is not None and d[0] is None and d[1] is None, d  # #9974 R1


def test_apply_supersessions_chain_mixed_id_name_forms(sdk):
    """#2249: chains are naturally MIXED-FORM — the extractor emits the
    superseded side as the graph ID when the object pre-exists
    (extractor_v2.py:5836) while supersedes_by is always the NAME
    (commit_schema.py:776). So the chain records are X.supersedes_by = name
    'mx-B' (id-form-free) and Y.superseded = B's canonical id
    obj-<sha26('mx-B')>. Reverse emission must STILL converge. This test
    forces the fold-order pre-pass to resolve BOTH sides against the graph
    (id-form ref + name-form successor) — raw string comparison would miss
    the edge (name != id string)."""
    from _node_ids import node_id

    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "mx-A", objectKind="core:strategy")
    sdk.create_entity("object", "mx-B", objectKind="core:strategy")
    sdk.create_entity("object", "mx-C", objectKind="core:strategy")
    b_id = node_id(proj, "Object", "mx-B")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": b_id, "supersedes_by": "mx-C",
          "evidence": "c replaces b (id-form ref)"},
         {"superseded": "mx-A", "supersedes_by": "mx-B",
          "evidence": "b replaces a (name-form successor)"}],
        session_id="sess_mx", warn=warns.append)
    assert applied == 2, f"mixed-form chain must converge: {warns}"
    assert warns == [], warns
    assert _entity_fold_state(proj, "mx-A") == ("superseded", "mx-B")
    assert _entity_fold_state(proj, "mx-B") == ("superseded", "mx-C")


def test_apply_supersessions_chain_legacy_noncanonical_mid_node(sdk):
    """#2249: a chain whose middle node carries a NON-canonical id (legacy
    raw-Cypher write with an explicit pre-canonical id — the
    test_status_projection.py:399 registration-id class) must still
    converge. This discriminates PROBE-based fold-order resolution from
    canonical-id MATH (obj-<sha26(name)>): math would fail to see the edge
    (actual id != computed id) and the reverse-order divergence would
    survive. The id-less inverse is pinned separately (legacy id-less
    mid-node record stays skipped — today's semantics)."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "lc-A", objectKind="core:strategy")
    sdk.create_entity("object", "lc-C", objectKind="core:strategy")
    # raw legacy mid-node with an explicit NON-canonical id
    proj.g.query(
        "CREATE (o:Object {id:'github-issue-2249-lc-B', "
        "name:'lc-B', status:'live'})")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "github-issue-2249-lc-B", "supersedes_by": "lc-C",
          "evidence": "c replaces b"},
         {"superseded": "lc-A", "supersedes_by": "lc-B",
          "evidence": "b replaces a"}],
        session_id="sess_lc", warn=warns.append)
    assert applied == 2, \
        f"chain through a non-canonical id must converge: {warns}"
    assert warns == [], warns
    assert _entity_fold_state(proj, "lc-A") == ("superseded", "lc-B")
    assert _entity_fold_state(proj, "lc-B") == ("superseded", "lc-C")
    rows = proj.g.query(
        "MATCH (o:Object {name:'lc-B'}) RETURN o.supersededBy",
    ).result_set
    assert rows and rows[0][0] == "lc-C", rows


def test_apply_supersessions_inpayload_identical_to_guard_h(sdk):
    """#2249 regression pin (the gate IS the discriminator): when B is
    ALREADY terminal BEFORE the payload (folded by an earlier commit —
    guard-(h) semantics) and the payload REDUNDANTLY re-asserts [B→C, A→B],
    A must STAY LIVE (applied=0): A→B sorts first but its fold-time gate
    sees B's PRE-payload terminal status (nothing folded yet) → skip. The
    sort must never turn a pre-payload-terminal successor into a fold."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "gh-A", objectKind="core:strategy")
    sdk.create_entity("object", "gh-B", objectKind="core:strategy")
    sdk.create_entity("object", "gh-C", objectKind="core:strategy")
    # prior commit folds B→C (B terminal pre-payload)
    prior = apply_supersessions(
        proj, sdk,
        [{"superseded": "gh-B", "supersedes_by": "gh-C",
          "evidence": "prior commit"}],
        session_id="sess_gh1")
    assert prior == 1
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "gh-B", "supersedes_by": "gh-C",
          "evidence": "redundant dedup"},
         {"superseded": "gh-A", "supersedes_by": "gh-B",
          "evidence": "records a onto pre-terminal b"}],
        session_id="sess_gh2", warn=warns.append)
    assert applied == 0, \
        f"A must stay live (gate is the discriminator): {warns}"
    a = _entity_fold_state(proj, "gh-A")
    assert a is not None and a[0] is None and a[1] is None, a  # #9974 R1
    assert _entity_fold_state(proj, "gh-B") == ("superseded", "gh-C")
    assert _object_superseded_events(proj) == 1, \
        "no second journal — B→C deduped silently, A→B skipped"


def test_apply_supersessions_cycle_deterministic(sdk):
    """#2249 regression pin: a same-payload cycle [A→B, B→A] has no total
    fold order → payload order wins (deterministic): the first-emitted
    claim folds, the second gate-skips (its successor is terminal) with the
    keep-first warn, NO exception, applied=1. Both emission orders
    asserted. Pre-fix behavior, pinned."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()

    def _run(prefix: str, records: list[dict]) -> None:
        for n in ("-A", "-B"):
            sdk.create_entity("object", prefix + n,
                              objectKind="core:strategy")
        warns: list[str] = []
        applied = apply_supersessions(proj, sdk, records,
                                      session_id="sess_cyc_" + prefix,
                                      warn=warns.append)
        assert applied == 1, f"[{prefix}] first-emitted claim folds: {warns}"
        assert any("keep-first" in w or "no visible successor" in w
                   for w in warns), f"[{prefix}] second claim warns: {warns}"
    _run("c1", [
        {"superseded": "c1-A", "supersedes_by": "c1-B", "evidence": ""},
        {"superseded": "c1-B", "supersedes_by": "c1-A", "evidence": ""},
    ])
    _run("c2", [
        {"superseded": "c2-B", "supersedes_by": "c2-A", "evidence": ""},
        {"superseded": "c2-A", "supersedes_by": "c2-B", "evidence": ""},
    ])
    assert _entity_fold_state(proj, "c1-A") == ("superseded", "c1-B")
    c1b = _entity_fold_state(proj, "c1-B")
    assert c1b is not None and c1b[0] is None, c1b  # #9974 R1
    assert _entity_fold_state(proj, "c2-B") == ("superseded", "c2-A")
    c2a = _entity_fold_state(proj, "c2-A")
    assert c2a is not None and c2a[0] is None, c2a  # #9974 R1


def test_apply_supersessions_same_ref_stability(sdk):
    """#2249 regression pin: same-ref divergent claims in ONE payload
    [A→B, A→C] have no dependency edge (disjoint objects) → STABLE payload
    order keeps first-emitted-wins (A.sb=B); reversed [A→C, A→B] → A.sb=C.
    The sort must not destabilize keep-first within one payload."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()

    def _run(prefix: str, winner: str) -> None:
        for n in ("-A", "-B", "-C"):
            sdk.create_entity("object", prefix + n,
                              objectKind="core:strategy")
        warns: list[str] = []
        records = [{"superseded": prefix + "-A", "supersedes_by": prefix + "-B",
                    "evidence": ""},
                   {"superseded": prefix + "-A", "supersedes_by": prefix + "-C",
                    "evidence": ""}]
        if winner == "C":
            records.reverse()
        applied = apply_supersessions(proj, sdk, records,
                                      session_id="sess_sr_" + prefix,
                                      warn=warns.append)
        assert applied == 1, f"[{prefix}] first-emitted claim folds: {warns}"
        assert _entity_fold_state(proj, prefix + "-A") == (
            "superseded", prefix + "-" + winner), \
            f"[{prefix}] first-emitted claim must win"
    _run("sr1", "B")
    _run("sr2", "C")


def test_apply_supersessions_cycle_chain_entangled_payload_order(sdk):
    """#2249 regression pin (plan-review P2, round 2): a cycle entangled with a
    chain in ONE payload has no total order — the whole block falls back to
    PAYLOAD order (deterministic, emission-literal — pre-fix parity). Two
    permutations, both asserting applied=2 with A.sb=B, B.sb=C, each
    exercising a DIFFERENT skip branch on the cyclic record B→A:
    e1 [A→B, B→A, B→C]: A→B folds A; B→A gate-skips (its successor A is
    recall-excluded — no visible successor warn, B is still live at that
    point); B→C folds B.
    e2 [A→B, B→C, B→A]: A→B folds A; B→C folds B; B→A keep-first-warns
    (its ref B is now terminal with a DIVERGENT stored fold C).
    A future Kahn/leftover change that hoists B→C ahead of A→B (terminalizing
    B first) would silently drop A's fold — these pins lock the fallback.
    (Round-1 e2 emission [B→C, B→A, A→B] was WRONG — payload-order fallback
    folds B→C first and the visible-successor gate keeps A live: that arm
    asserted an unreachable applied=2. Permutations are emission-literal and
    only orders with A→B first can land two folds.)"""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()

    def _run(prefix: str, records: list[dict]) -> None:
        for n in ("-A", "-B", "-C"):
            sdk.create_entity("object", prefix + n,
                              objectKind="core:strategy")
        warns: list[str] = []
        applied = apply_supersessions(proj, sdk, records,
                                      session_id="sess_ecc_" + prefix,
                                      warn=warns.append)
        assert applied == 2, \
            f"[{prefix}] A→B and B→C must fold (payload-order fallback): {warns}"
        assert _entity_fold_state(proj, prefix + "-A") == (
            "superseded", prefix + "-B")
        assert _entity_fold_state(proj, prefix + "-B") == (
            "superseded", prefix + "-C")
    _run("e1", [
        {"superseded": "e1-A", "supersedes_by": "e1-B", "evidence": ""},
        {"superseded": "e1-B", "supersedes_by": "e1-A", "evidence": ""},
        {"superseded": "e1-B", "supersedes_by": "e1-C", "evidence": ""},
    ])
    _run("e2", [
        {"superseded": "e2-A", "supersedes_by": "e2-B", "evidence": ""},
        {"superseded": "e2-B", "supersedes_by": "e2-C", "evidence": ""},
        {"superseded": "e2-B", "supersedes_by": "e2-A", "evidence": ""},
    ])


def test_apply_supersessions_cycle_predecessor_hoisted(sdk):
    """#2249 (plan-review round 3 / second-model P2-1): a record whose fold
    FEEDS a cycle (its successor is a cycle member) is hoisted AHEAD of the
    cycle block by the Kahn pass — deterministic, monotonic, garbage-in-only
    (contradictory cyclic input; hoisting can only ADD folds — the hoisted
    record folds onto the cycle member while it is still live, and never
    removes a fold from the cycle block itself). Payload [A→B, B→A, C→A]:
    C→A folds onto the live A first (applied), then the A↔B cycle block
    folds A→B (B→A gate-skips). End state C.sb=A, A.sb=B, B live, applied=2.
    PRE-FIX (payload order): A→B folds A → B→A and C→A both gate-skip
    (successor A terminal) → applied=1, C stays live. This arm is RED
    pre-fix (discriminates the hoist) — it is NOT a regression pin."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    for n in ("h3-A", "h3-B", "h3-C"):
        sdk.create_entity("object", n, objectKind="core:strategy")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "h3-A", "supersedes_by": "h3-B", "evidence": ""},
         {"superseded": "h3-B", "supersedes_by": "h3-A", "evidence": ""},
         {"superseded": "h3-C", "supersedes_by": "h3-A", "evidence": ""}],
        session_id="sess_h3", warn=warns.append)
    assert applied == 2, \
        f"C→A must fold onto the live cycle member before the cycle block: {warns}"
    assert _entity_fold_state(proj, "h3-C") == ("superseded", "h3-A")
    assert _entity_fold_state(proj, "h3-A") == ("superseded", "h3-B")
    b = _entity_fold_state(proj, "h3-B")
    assert b is not None and b[0] is None, b  # #9974 R1


def test_apply_supersessions_chain_idless_target_is_refused(sdk):
    """#3590 (re-derives #2249 P2-2): in a chain whose HEAD is id-less, only
    the addressable link folds — the id-less link is REFUSED, not folded.

    #2249 pinned the pre-#3590 behaviour: an id-less target folded by NAME via
    the loop's fallback, so [C→D, mid→C] landed BOTH folds (applied=2,
    mid.sb=C, C.sb=D). #3590 deleted the name fallback (identity is the minted
    id), so ``mid→C`` is refused while the addressable ``C→D`` still folds —
    applied=1. This pin replaces ``test_apply_supersessions_chain_idless_target_converges``,
    which asserted the name fallback and was left stale by that change (RED on
    CI jobs `test-slow (e)` / `ci-introduced-failure` at ``9e18023da01f``).

    ⛔ The point of pinning it in a CHAIN is the ordering guarantee #2249 was
    about: the pre-pass still sorts the id-less record normally (it is a needer
    of its successor), so the refusal is a MAIN-LOOP decision, not an accident
    of payload order. What it must not do is take C's fold down with it.
    """
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "it-C", objectKind="core:strategy")
    sdk.create_entity("object", "it-D", objectKind="core:strategy")
    # raw legacy id-less mid node (NO id property at all)
    proj.g.query("CREATE (o:Object {name:'it-mid', status:'live'})")
    rows = proj.g.query(
        "MATCH (o:Object {name:'it-mid'}) RETURN o.id",
    ).result_set
    assert rows and rows[0][0] is None, f"fixture must be id-less: {rows!r}"
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "it-C", "supersedes_by": "it-D",
          "evidence": "d replaces c"},
         {"superseded": "it-mid", "supersedes_by": "it-C",
          "evidence": "c replaces mid (id-less head)"}],
        session_id="sess_it", warn=warns.append)
    assert applied == 1, \
        f"only the addressable link folds; the id-less one is refused: {warns}"
    assert len(warns) == 1 and "it-mid" in warns[0] and "#3590" in warns[0], \
        warns
    # the refusal is LOCAL: the id-less head is untouched...
    # The fixture raw-writes `it-mid` with `status:'live'` — the literal holds.
    assert _entity_fold_state(proj, "it-mid") == ("live", None), \
        _entity_fold_state(proj, "it-mid")
    # ...and the addressable link in the same chain still lands.
    assert _entity_fold_state(proj, "it-C") == ("superseded", "it-D")


def test_apply_supersessions_selfref_dupname_keep_first_stable(sdk):
    """#2249 regression pin (code-review P2-1, second-model): when a
    record's successor name resolves back onto its OWN target via a
    duplicate-name carrier (self-referential mixed id/name claim against a
    dup-named distinct carrier), the pre-pass must NOT create an edge from
    it — the fold-time gate excludes the target itself by construction, so
    such an edge is spurious and would hoist the self-referential claim
    ahead of a divergent first-emitted sibling, FLIPPING the keep-first
    winner. Payload [B→C, Y] where B (id-B) shares name 'plan-X' with a
    duplicate B' (id-B-dup): B→C (first-emitted) must win — B.sb='plan-C',
    Y keep-first-warns, applied=1. (Green pre-fix: no sort. Green with the
    guard. RED on an unguarded pre-pass: Y would fold B.sb='plan-X' first.)
    See test_apply_supersessions_same_ref_stability for the plain same-ref
    stability contract this extends."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-C", objectKind="core:strategy")
    # duplicate-named carriers of 'plan-X' with explicit ids (legacy/raw)
    proj.g.query(
        "CREATE (o:Object {id:'sf-id-B', name:'plan-X', status:'live'})")
    proj.g.query(
        "CREATE (o:Object {id:'sf-id-B-dup', name:'plan-X', status:'live'})")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "sf-id-B", "supersedes_by": "plan-C",
          "evidence": "b replaced by c (first-emitted)"},
         {"superseded": "sf-id-B", "supersedes_by": "plan-X",
          "evidence": "self-referential claim onto own name"}],
        session_id="sess_sf", warn=warns.append)
    assert applied == 1, f"first-emitted claim wins: {warns}"
    b = _entity_fold_state(proj, "plan-X")
    assert b is not None, b
    # B and B' share the name — the fold landed on ONE carrier by id (sf-id-B);
    # assert via the id-carrying probe that the FIRST-EMITTED successor won.
    rows = proj.g.query(
        "MATCH (o:Object {id:'sf-id-B'}) RETURN o.status, o.supersededBy",
    ).result_set
    assert rows and rows[0][0] == "superseded" and rows[0][1] == "plan-C", rows
    assert any("keep-first" in w for w in warns), \
        f"divergent second claim must keep-first warn: {warns}"


def test_apply_supersessions_cycle_and_entangled_reverse_emission_literal(sdk):
    """#2249 determinism pins (code-review P2): cycle/entangled payloads in
    REVERSE emissions stay emission-LITERAL and deterministic (payload-order
    fallback — no exception, applied counts pinned). Arms:
    (a) 3-cycle [C→A, B→C, A→B] reverse (payload-order fallback): C→A folds
    C; B→C gate-skips (successor C already terminal); A→B folds A (B still
    live) → applied=2, C.sb=A, A.sb=B, B LIVE (B→C is the skipped link —
    emission-literal, not the "chain" a human might expect).
    (b) entangled [B→C, B→A, A→B]: B→C folds B (applied), B→A keep-first-
    warns, A→B gate-skips → applied=1, B.sb=C, A live.
    (c) entangled [B→A, B→C, A→B]: B→A folds B (applied), B→C keep-first-
    warns, A→B gate-skips → applied=1, B.sb=A, A live.
    Each asserts the exact pre-fix-parity outcome so a future Kahn/leftover
    change cannot silently shift an unpinned arm."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()

    def _seed(prefix: str) -> None:
        for n in ("-A", "-B", "-C"):
            sdk.create_entity("object", prefix + n,
                              objectKind="core:strategy")

    # (a) pure 3-cycle, reverse emission
    _seed("cy3")
    warns_a: list[str] = []
    applied_a = apply_supersessions(
        proj, sdk,
        [{"superseded": "cy3-C", "supersedes_by": "cy3-A", "evidence": ""},
         {"superseded": "cy3-B", "supersedes_by": "cy3-C", "evidence": ""},
         {"superseded": "cy3-A", "supersedes_by": "cy3-B", "evidence": ""}],
        session_id="sess_cy3", warn=warns_a.append)
    assert applied_a == 2, f"3-cycle folds first two emitted: {warns_a}"
    assert any("keep-first" in w or "no visible successor" in w
               for w in warns_a), warns_a
    c = _entity_fold_state(proj, "cy3-C")
    assert c == ("superseded", "cy3-A"), c
    assert _entity_fold_state(proj, "cy3-A") == ("superseded", "cy3-B")
    b_live = _entity_fold_state(proj, "cy3-B")
    assert b_live is not None and b_live[0] is None, b_live  # #9974 R1

    # (b) entangled reverse [B→C, B→A, A→B] — A stays live (emission-literal)
    _seed("re1")
    warns_b: list[str] = []
    applied_b = apply_supersessions(
        proj, sdk,
        [{"superseded": "re1-B", "supersedes_by": "re1-C", "evidence": ""},
         {"superseded": "re1-B", "supersedes_by": "re1-A", "evidence": ""},
         {"superseded": "re1-A", "supersedes_by": "re1-B", "evidence": ""}],
        session_id="sess_re1", warn=warns_b.append)
    assert applied_b == 1, f"payload-order fallback: {warns_b}"
    b = _entity_fold_state(proj, "re1-B")
    assert b == ("superseded", "re1-C"), b
    a_b = _entity_fold_state(proj, "re1-A")
    assert a_b is not None and a_b[0] is None, a_b  # #9974 R1

    # (c) entangled [B→A, B→C, A→B] — garbage claim wins the middle (literal)
    _seed("re2")
    warns_c: list[str] = []
    applied_c = apply_supersessions(
        proj, sdk,
        [{"superseded": "re2-B", "supersedes_by": "re2-A", "evidence": ""},
         {"superseded": "re2-B", "supersedes_by": "re2-C", "evidence": ""},
         {"superseded": "re2-A", "supersedes_by": "re2-B", "evidence": ""}],
        session_id="sess_re2", warn=warns_c.append)
    assert applied_c == 1, f"payload-order fallback: {warns_c}"
    b2 = _entity_fold_state(proj, "re2-B")
    assert b2 == ("superseded", "re2-A"), b2
    a_c = _entity_fold_state(proj, "re2-A")
    assert a_c is not None and a_c[0] is None, a_c  # #9974 R1


def test_apply_supersessions_self_supersession_skipped(sdk):
    """#2164 review (P1 — ISSUE A): a SELF-supersession record —
    superseded == supersedes_by (the same ref string) — must be SKIPPED
    with a warning (applied=0) and leave the Object untouched. Pre-fix the
    entity lane applied it with applied=1: the LIVE Object folded to
    status='superseded', supersededBy=<itself> — permanently removing it
    from recall_state's default view — and a durable self-referential
    ObjectSuperseded was journaled. Every sibling path guards this (the
    replaced eval inline loop's old_id == new_id → continue;
    supersede_point raises on old==new; the producer-side id-match
    short-circuits before its kind filter) — this consumer-side guard is
    the defense-in-depth sink, placed before the pt_/entity dispatch so it
    guards BOTH lanes (the pt_ self-ref previously tripped supersede()'s
    raise into a spurious "failed" warning)."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": "plan-X", "supersedes_by": "plan-X",
          "evidence": "self lifecycle"}],
        session_id="sess_self", warn=warns.append)
    assert applied == 0, "self-supersession must never apply"
    assert any("self-supersession" in w for w in warns), warns
    state = _entity_fold_state(proj, "plan-X")
    # #9974 R1: ``plan-X`` was created with no status, so its birth status is
    # ABSENT, not the fabricated ``'live'`` the fold used to seed. ``(None,
    # None)`` keeps BOTH claims of this leg discriminating: a self-fold reads
    # ``('superseded', 'plan-X')``, and a reinstated fabrication reads
    # ``('live', None)``.
    assert state == (None, None), \
        f"self-supersession folded plan-X onto itself: {state!r}"
    assert _object_superseded_events(proj) == 0, \
        "no ObjectSuperseded may be journaled for a self-supersession"


def test_apply_supersessions_pt_self_supersession_skipped(sdk):
    """#2164 review (P1 — ISSUE A, pt_ lane): the same self-supersession
    guard fires for point records — a pt_ ref superseding ITSELF is a
    meaningless record, skipped with the same warning (pre-fix it fell
    through to sdk.supersede_knowledge() whose old==new guard raised, surfacing as a
    spurious "point supersede ... failed" warning with no better signal)."""
    from tortoise.commit_ops import apply_supersessions
    from tortoise.commit_schema import point_content_id

    proj = sdk._get_proj()
    pid = point_content_id("self-supersession pt content")
    sdk._create_point("statement", "self-supersession pt content", id=pid,
                     status="live")
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": pid, "supersedes_by": pid, "evidence": "pt"}],
        session_id="sess_self_pt", warn=warns.append)
    assert applied == 0
    assert any("self-supersession" in w for w in warns), warns
    assert not any("failed" in w for w in warns), \
        f"pt_ self-ref must not surface as a supersede() failure: {warns}"
    rows = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.status",
        params={"id": pid}).result_set
    assert rows and rows[0][0] == "live", \
        "the self-referencing point must stay live"  # :Point keeps its seed


def test_apply_supersessions_mixed_id_name_self_alias_skipped(sdk):
    """#2164 review (P1 advisory): the string-equality self-guard only
    catches ref == supersedes_by on the SAME string — a MIXED id/name
    self-reference (superseded = the Object's canonical id,
    supersedes_by = that same Object's name) must ALSO be skipped. The
    successor visibility probe resolves the successor's id; when it equals
    the ref-side resolution's id, both sides are the SAME Object → folding
    would set status='superseded', supersededBy=<its own name> and remove
    the live Object from recall_state's default view (ISSUE A harm class).
    Id equality is unambiguous; distinct-id duplicate names are a LEGIT
    supersession and must NOT be skipped."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    # canonical id minted by create_entity
    obj_id = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    assert obj_id, "create_entity must mint the canonical id"
    warns: list[str] = []
    # mixed alias: superseded = canonical id, supersedes_by = same Object's name
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": obj_id, "supersedes_by": "plan-X",
          "evidence": "self lifecycle (id/name alias)"}],
        session_id="sess_alias", warn=warns.append)
    assert applied == 0, "id/name-aliased self-supersession must never apply"
    assert any("self-supersession" in w for w in warns), warns
    state = _entity_fold_state(proj, "plan-X")
    # #9974 R1: absent birth status (see the self-supersession leg above) —
    # ``(None, None)`` reds both on a fold and on a reinstated fabrication.
    assert state == (None, None), \
        f"mixed alias folded plan-X onto itself: {state!r}"


def test_apply_supersessions_dup_name_successor_not_self(sdk):
    """#2164 review (P1 advisory, inverse + round-2 ISSUE 4): duplicate-
    named Objects (distinct canonical ids) do NOT make a supersession
    ambiguous — the fold stores only the successor DISPLAY string (never a
    node ref), so when a DISTINCT same-named successor exists, folding is
    deterministic and correct. Target A (named plan-X) superseded by
    "plan-X" where B (also named plan-X, live) exists → A IS superseded by
    B-in-effect: applied=1, A folded, B untouched. Self-alias fires ONLY
    when EVERY candidate is the target itself (no distinct successor) —
    covered by test_apply_supersessions_mixed_id_name_self_alias_skipped.
    Blind LIMIT 1 (pre-round-2) that picked A as its own successor would
    have been the self-fold; the alias scan makes the distinct successor
    visible."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    # object A named plan-X
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    id_a = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    # object B ALSO named plan-X — force a second, distinct-id node directly
    # (create_entity would dedup by name; the raw write models a legacy/corrupt
    # duplicate-name state the helper must tolerate)
    proj.g.query(
        "CREATE (o:Object {id:$id, name:$n, kind:$k, status:'live'})",
        params={"id": "obj-planx-dup-b", "n": "plan-X",
                "k": "core:strategy"})
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": id_a, "supersedes_by": "plan-X",
          "evidence": "A replaced by duplicate-named B"}],
        session_id="sess_dup", warn=warns.append)
    assert applied == 1, "A IS superseded — a distinct successor exists"
    assert not any("self-supersession" in w for w in warns), warns
    rows = proj.g.query(
        "MATCH (o:Object {name:'plan-X'}) RETURN o.id, o.status, "
        "o.supersededBy").result_set
    by_id = {r[0]: (r[1], r[2]) for r in rows}
    assert by_id[id_a] == ("superseded", "plan-X"), \
        f"A must fold to superseded by plan-X: {by_id}"
    # `obj-planx-dup-b` is raw-written with `status:'live'` — the literal holds.
    assert by_id["obj-planx-dup-b"] == ("live", None), \
        f"B (the distinct successor) must stay live: {by_id}"


def test_apply_supersessions_dead_dup_candidate_skipped(sdk):
    """#2164 round-3 review: the fold-through decision needs a LIVE
    distinct successor. A (live, named plan-X) superseded by "plan-X" where
    the ONLY other plan-X carrier (B) is already TERMINAL (superseded) →
    folding A would leave NO visible Object under that name (A now dead, B
    already dead — recall_state excludes terminal Objects): the exact
    dangling-successor harm the successor-visibility probe prevents. Must
    warn + skip (applied=0, A stays live)."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    id_a = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    # second plan-X carrier, already superseded (terminal)
    proj.g.query(
        "CREATE (o:Object {id:$id, name:$n, kind:$k, status:'superseded', "
        "supersededBy:'plan-Y'})",
        params={"id": "obj-planx-dead", "n": "plan-X",
                "k": "core:strategy"})
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": id_a, "supersedes_by": "plan-X",
          "evidence": "A replaced by the dead duplicate"}],
        session_id="sess_dead", warn=warns.append)
    assert applied == 0, "no visible successor — fold must not apply"
    assert any("no visible successor" in w for w in warns), warns
    rows = proj.g.query(
        "MATCH (o:Object {name:'plan-X'}) RETURN o.id, o.status").result_set
    by_id = {r[0]: r[1] for r in rows}
    # #9974 R1: `A` is born status-less (derived-or-absent) and an absent
    # status READS live; a fold would store `'superseded'` and red here.
    assert by_id[id_a] is None, \
        f"A must stay live — its only successor carrier is dead: {by_id}"
    assert by_id["obj-planx-dead"] == "superseded", by_id


def test_apply_supersessions_deprecated_carrier_skipped(sdk):
    """#2164 round-4 review (P1-1): the visible-successor gate must use
    recall_state's OBJECT exclusion set — a DEPRECATED successor is recall-
    INVISIBLE (enters the FTS pool but never the state view) even though
    'deprecated' is not in the point-terminal vocabulary set. A (live,
    named plan-X) superseded by "plan-X" where the only other carrier (B)
    is deprecated → no visible successor → warn + skip (applied=0)."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    id_a = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    proj.g.query(
        "CREATE (o:Object {id:$id, name:$n, kind:$k, status:'deprecated'})",
        params={"id": "obj-planx-dep", "n": "plan-X",
                "k": "core:strategy"})
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": id_a, "supersedes_by": "plan-X",
          "evidence": "A replaced by the deprecated duplicate"}],
        session_id="sess_dep", warn=warns.append)
    assert applied == 0, "deprecated carrier is recall-invisible — no fold"
    assert any("no visible successor" in w for w in warns), warns
    rows = proj.g.query(
        "MATCH (o:Object {name:'plan-X'}) RETURN o.id, o.status").result_set
    by_id = {r[0]: r[1] for r in rows}
    # #9974 R1: derived-or-absent — absent READS live; a fold still reds.
    assert by_id[id_a] is None, \
        f"A must stay live — its only other carrier is deprecated: {by_id}"


def test_apply_supersessions_idless_live_carrier_skipped(sdk):
    """#2164 round-4 review (P1-2): an id-less Object is recall-INVISIBLE
    regardless of status (retrieval keys on o.id — name query, kind scan,
    and recall_state all exclude id-less rows). A (canonical, live, named
    plan-X) superseded by "plan-X" where the only other carrier is a raw
    id-less LIVE Object → no VISIBLE successor → warn + skip (applied=0),
    not a fold onto an unseen carrier."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    id_a = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    # raw legacy id-less carrier — no id property, status live
    proj.g.query(
        "CREATE (o:Object {name:$n, kind:$k, status:'live'})",
        params={"n": "plan-X", "k": "core:strategy"})
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": id_a, "supersedes_by": "plan-X",
          "evidence": "A replaced by the id-less duplicate"}],
        session_id="sess_idless", warn=warns.append)
    assert applied == 0, "id-less carrier is recall-invisible — no fold"
    assert any("no visible successor" in w for w in warns), warns
    rows = proj.g.query(
        "MATCH (o:Object {name:'plan-X'}) RETURN o.id, o.status").result_set
    by_id = {r[0]: r[1] for r in rows}
    # #9974 R1: derived-or-absent — absent READS live; a fold still reds.
    assert by_id[id_a] is None, \
        f"A must stay live — its only other carrier is id-less: {by_id}"


def test_apply_supersessions_outdated_carrier_folds(sdk):
    """#2164 round-4 review (P2-1, inverse): 'outdated' IS visible in
    recall_state's default OBJECT view (it is in the point-terminal
    vocabulary, NOT the object exclusion tuple). A (live, named plan-X)
    superseded by "plan-X" where the only other carrier is outdated → a
    VISIBLE successor exists → fold proceeds (applied=1)."""
    from tortoise.commit_ops import apply_supersessions

    proj = sdk._get_proj()
    sdk.create_entity("object", "plan-X", objectKind="core:strategy")
    id_a = proj.g.query(
        "MATCH (o:Object {name:$n}) RETURN o.id",
        params={"n": "plan-X"}).result_set[0][0]
    proj.g.query(
        "CREATE (o:Object {id:$id, name:$n, kind:$k, status:'outdated'})",
        params={"id": "obj-planx-old", "n": "plan-X",
                "k": "core:strategy"})
    warns: list[str] = []
    applied = apply_supersessions(
        proj, sdk,
        [{"superseded": id_a, "supersedes_by": "plan-X",
          "evidence": "A replaced by the outdated duplicate"}],
        session_id="sess_old", warn=warns.append)
    assert applied == 1, "outdated carrier IS visible — fold applies"
    assert not any("no visible successor" in w for w in warns), warns
    rows = proj.g.query(
        "MATCH (o:Object {name:'plan-X'}) RETURN o.id, o.status").result_set
    by_id = {r[0]: r[1] for r in rows}
    assert by_id[id_a] == "superseded", by_id
    assert by_id["obj-planx-old"] == "outdated", \
        "the outdated carrier must be untouched"


# ── M2 branch (behind TORTOISE_SESSION_EXTRACTOR=m2) — seam tests call the
#    method directly (no env var needed) ─────────────────────────────────

def test_extract_session_llm_failure_is_structured_not_raised(sdk, monkeypatch):
    """P1: M2 LLM failure returns meta mode='error' with the exception class
    preserved (P2 needs TypeName to classify fatal 4xx) — never raises."""
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _FailingSessionExtractor())
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "error"
    assert extracted == []
    assert any("RuntimeError" in e and "500" in e for e in meta["errors"])


def test_extract_session_llm_partial_emission_reports_points(sdk, monkeypatch):
    """P1: a run that emitted points then failed reports them (extracted>0
    with ok=False — the caller's ok flag is the success signal)."""
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _PartialFailingSessionExtractor())
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "error"
    assert len(extracted) >= 1, "partial points must still be reported"
    assert any("RuntimeError" in e for e in meta["errors"])


def test_extract_session_llm_fold_failure_is_structured(sdk, monkeypatch):
    """P1: a failure AFTER run() (fold) stays inside the fail-closed surface
    — no raw exception after partial writes. Partial emitter documents the
    orphan window (projection writes points during run(); a fold failure
    leaves unowned statement nodes — accepted and visible, not silent)."""
    import tortoise.projection as proj

    class _BoomFoldCaller:
        version = "boom-fold@0"

        def run(self, transcript, source_id, api):
            api.add_point("decision: ship serve first", {"source": source_id})

    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _BoomFoldCaller())
    monkeypatch.setattr(proj, "fold",
                        lambda events: (_ for _ in ()).throw(RuntimeError("fold blew up")))
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "error"
    assert extracted == []
    assert any("fold blew up" in e for e in meta["errors"])


def test_extract_session_llm_wiring_failure_is_structured(sdk, monkeypatch):
    """P1: a mid-CONTAINS-wiring failure stays inside the fail-closed surface
    and the response never silently diverges from the graph: points wired
    before the raise are reported; graph-side orphan state is pinned.
    NOTE: the wiring query MATCHes the Session — pre-create it (the seam
    bypasses capture_session, which is what creates the Session)."""
    sdk._get_proj().g.query("MERGE (s:Session {id:'sess_p1'})")

    class _EmitThenBoomWiring:
        version = "wiring-boom@0"

        def run(self, transcript, source_id, api):
            api.add_point("decision: ship serve first", {"source": source_id})
            api.add_point("decision: deploy second", {"source": source_id})

    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmitThenBoomWiring())
    proj = sdk._get_proj()
    _raw = proj.g._g
    _real_query = _raw.query  # _GuardedGraph.query is a read-only slot method
    calls = {"n": 0}

    def _boom_on_second(query, **params):
        if "CONTAINS" in query:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("falkordb transient write failure")
        return _real_query(query, **params)

    monkeypatch.setattr(_raw, "query", _boom_on_second)
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "error"
    assert any("transient write failure" in e for e in meta["errors"])
    assert len(extracted) == 1, "the point wired before the failure stays reported"
    proj = sdk._get_proj()
    stmts = proj.g.query(
        "MATCH (p:Point) WHERE p.pointKind IS NULL RETURN count(p)").result_set
    assert stmts[0][0] == 2, "both emitted points exist in the graph (orphan pinned)"
    wired_n = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE p.pointKind IS NULL RETURN count(p)",
        params={"sid": "sess_p1"}).result_set
    assert wired_n[0][0] == 1, "exactly one point is CONTAINS-wired (the reported one)"


def test_extract_session_llm_empty_guard_is_self_consistent(sdk):
    """P1 (D2): the internal empty-transcript guard (defense-in-depth) must
    report an error entry — a regression to errors=[] would make capture
    compute ok=True on the empty path (the 'lying extraction_mode' bug)."""
    for conv in ([], [{"role": "user", "content": "ok"}]):
        extracted, meta = sdk._extract_session_llm(
            conv, "sess_p1", "2026-08-20T00:00:00+00:00")
        assert meta["mode"] == "empty", meta
        assert extracted == []
        assert any("empty" in e.lower() for e in meta["errors"]), meta
        assert meta["warnings"] == []


def test_extract_session_llm_zero_output_warns(sdk, monkeypatch):
    """P1: completed-but-empty M2 extraction is an additive warning, not a
    silent 0 and not a fake failure."""
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "llm"
    assert extracted == []
    assert any("no points" in w for w in meta["warnings"])
    assert meta["errors"] == []


def test_extract_session_llm_passthroughs_source_turn_id(sdk, monkeypatch):
    """E3 passthrough (M2 carrier): source_turn_id injected via
    add_point(**fields) — the carrier E3's projection will use — flows
    through `props` unchanged. (A synthetic PointUpdated event does NOT
    fold; the test uses the real carrier.)"""
    from tortoise.api import EventAPI

    class _StampingAPI(EventAPI):
        def add_point(self, content, provenance, **fields):
            fields["source_turn_id"] = "session_x_t0"
            return super().add_point(content, provenance, **fields)

    monkeypatch.setattr("tortoise.api.EventAPI", _StampingAPI)
    extracted, _meta = sdk._extract_session_llm(
        CONV, "sess_p1", "2026-08-20T00:00:00+00:00")
    assert extracted, "CONV must extract points"
    assert any(p.get("props", {}).get("source_turn_id") == "session_x_t0"
               for p in extracted), extracted


# #3778: the M2 lane's `props` describes the NODE, never the folded statement
# dict. The seam's write is the shared EventAPI → projection door, so a field
# that belongs to a FOLDED canonical (written by an earlier occurrence) is a
# value the node does not hold. Echoing the folded dict advertised it anyway —
# the #2813 symptom on the M2 lane, in both directions.
#
# #8006 UPDATE: `search_keys` no longer belongs in that "does not hold" class.
# The shared projection writer now applies the R2 D3 flatten rule on the
# payload (`projection/entities.py::flatten_search_keys_prop`, called from
# `_upsert_point_props`), so this door stores the space-joined STRING exactly
# as `create_point` does. The divergence the test below still guards is
# REPRESENTATION: the payload says `["alpha", "beta"]`, the node says
# `"alpha beta"`, so a payload echo advertises the list — the same #2813
# symptom, one layer down.

class _E3FieldsExtractor:
    """Emits ONE point with the four E3 fields (plus E4 spans) passed as
    TOP-LEVEL ``add_point(**fields)`` — the shape `_extract_session_llm`
    reports straight off the folded statement dict."""
    version = "m2-e3fields@0"

    def run(self, transcript, source_id, api):
        from tortoise.api import provenance

        api.add_point(
            "decision: ship serve first",
            provenance(source_id, [0, 10], quote="q nested",
                       extracted_by="probe@0"),
            quote="q top", when="2026-08-01", source_turn_id="turn-7",
            search_keys=["alpha", "beta"], span_start=0, span_end=10)


def test_extract_session_llm_reports_stored_props_not_the_folded_payload(
        sdk, monkeypatch, force_sparse_tfidf):
    """#3778 (create path): the response's ``props`` equals the resolved
    NODE's stored props — not the folded statement dict's. The probe-verified
    divergence: a payload echo advertised a field whose STORED form differs
    from the payload's — the #2813 symptom ("the reply looked correct while
    the node stored nothing") on the M2 lane.

    #8006 UPDATE: the E3 ``search_keys`` list IS now stored on this door — the
    shared projection writer flattens it to the graph's space-joined string
    (``flatten_search_keys_prop``). So the pinned divergence for that field is
    REPRESENTATION, not presence: the payload says ``["alpha", "beta"]`` and
    the node says ``"alpha beta"``. A payload echo would advertise the LIST.

    MUTATION THAT REDS THIS TEST: restore the payload echo
    (``props = {k: v for k, v in p.items() if k in
    _CAPTURE_PASSTHROUGH_PROPS}``) — ``search_keys`` reappears in the reply as
    ``["alpha", "beta"]`` instead of the stored ``"alpha beta"``."""
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _E3FieldsExtractor())
    proj = sdk._get_proj()
    proj.g.query("MERGE (s:Session {id:'sess_3778'})")
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_3778", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "llm" and len(extracted) == 1, (meta, extracted)
    entry = extracted[0]
    quote, when, sk, tid = _read_passthrough_props(sdk, entry["id"])
    assert (quote, when, tid) == ("q top", "2026-08-01", "turn-7")
    # #8006: the node HOLDS search_keys, in its canonical flattened form.
    assert sk == "alpha beta"
    # The reply is exactly what the graph holds, field for field (the same
    # read-back helper the v2 dedup-hit lane uses — one contract, both lanes).
    assert entry["props"] == sdk._read_capture_passthrough_props(
        proj, entry["id"]), entry["props"]
    assert entry["props"] == {
        "quote": "q top", "when": "2026-08-01",
        "source_turn_id": "turn-7", "span_start": 0, "span_end": 10,
        "search_keys": "alpha beta",
    }, entry["props"]
    # …and NOT the payload's list spelling (the representation trap above).
    assert entry["props"]["search_keys"] != ["alpha", "beta"], entry["props"]


def test_extract_session_llm_fold_reports_the_canonicals_stored_props(
        sdk, monkeypatch, force_sparse_tfidf):
    """#3778 (in-capture fold path): the duplicate is DETACH DELETEd and the
    entry reports the CANONICAL id, so its ``props`` must be the canonical's
    STORED values — the duplicate's payload (a different quote/when/
    source_turn_id) describes a node that no longer exists.

    MUTATION THAT REDS THIS TEST: restore the payload echo — the folded
    entry advertises ``q second``/``turn-2`` (the detached duplicate's) while
    its id names the node holding ``q first``/``turn-1``."""

    class _DuplicateExtractor:
        version = "m2-dup@0"

        def run(self, transcript, source_id, api):
            api.add_point("decision: ship serve first",
                          {"source": source_id},
                          quote="q first", when="2026-08-01",
                          source_turn_id="turn-1")
            api.add_point("decision: ship serve first",
                          {"source": source_id},
                          quote="q second", when="2026-08-02",
                          source_turn_id="turn-2")

    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _DuplicateExtractor())
    proj = sdk._get_proj()
    proj.g.query("MERGE (s:Session {id:'sess_3778_fold'})")
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_3778_fold", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "llm" and len(extracted) == 2, (meta, extracted)
    first, folded = extracted
    assert first["id"] == folded["id"], extracted
    assert folded["dedup"] == "content_hash_hit", folded
    # ONE node, so both entries must describe the SAME stored state.
    assert folded["props"] == first["props"] == {
        "quote": "q first", "when": "2026-08-01",
        "source_turn_id": "turn-1",
    }, extracted
    assert folded["props"] == sdk._read_capture_passthrough_props(
        proj, folded["id"]), folded["props"]


def test_extract_session_llm_in_tree_lane_advertises_nothing_unstored(
        sdk, force_sparse_tfidf):
    """#3778 parity pin (real in-tree M2 extractor, offline MockModel): the
    shipped extractor emits ``quote`` NESTED in provenance and never passes
    search_keys/source_turn_id, so every entry's ``props`` is ``{}`` because
    the NODES hold none — the read-back must not fabricate presence, and this
    lane's receipt is unchanged by the #3778 fix."""
    proj = sdk._get_proj()
    proj.g.query("MERGE (s:Session {id:'sess_3778_intree'})")
    extracted, meta = sdk._extract_session_llm(
        CONV, "sess_3778_intree", "2026-08-20T00:00:00+00:00")
    assert meta["mode"] == "llm" and extracted, (meta, extracted)
    for entry in extracted:
        assert entry["props"] == {}, entry
        stored = sdk._read_capture_passthrough_props(proj, entry["id"])
        assert stored == {}, (entry["id"], stored)
        quote, when, sk, tid = _read_passthrough_props(sdk, entry["id"])
        assert (quote, when, sk, tid) == (None, None, None, None), entry


# ── capture_session fail-closed assembly (both branches) ──────────────────

def test_capture_session_empty_conversation_fails_closed(sdk):
    """P1: empty conversation never ok=True — nothing committed, no Session
    stub, extraction_mode 'empty', turns=0 (E2E-8 owned negative)."""
    res = sdk._capture_session([])
    assert res["ok"] is False
    assert res["extraction_mode"] == "empty"
    assert res["turns"] == 0
    assert res["extracted"] == 0
    assert res["points"] == []
    assert any("empty" in e.lower() for e in res["errors"])
    assert res["warnings"] == []
    sessions = sdk._get_proj().g.query(
        "MATCH (s:Session) RETURN count(s)").result_set
    assert sessions[0][0] == 0, "nothing may be committed for an empty capture"


def test_capture_session_blank_conversation_fails_closed(sdk):
    """P1: whole-conversation blank (below-floor / whitespace / None /
    missing-key / 5000-char whitespace / falsy-0 / 2-char) → ok=False,
    mode='empty', turns=0. Floor boundary: exactly-3-char 'abc' is NON-blank.
    (Note: 'ab cd ef' is ONE 8-char sentence per _SENT — non-blank, so it is
    NOT in the blank set; the gate uses the real transcript signal.)

    ⛔ The last three rows are OVER-CAP blanks (#4897 round 11). The window
    appends a truncation marker to a body it clipped, so a blank turn past the
    cap has NON-blank TEXT at the gate while holding nothing extractable — the
    gate must judge the marker-free body. Before the fix, `" " * 5001` was
    admitted and stored as a marker-only turn, where main had refused it.

    ⛔ The `X`/single-dots/`marker + " "` rows exist because round 14's "a turn
    with no content yields no claims" rule (in `_session_llm_transcript`) refuses
    the blank and lookalike rows on its own, which left this test GREEN when the
    gate was reverted. They clip to a body with no >=3-char sentence, which the
    skip does NOT cover, so they pin `_capture_gate_window` again.

    ⛔ THE TOLERATED SET IS THE BLANK CONTRACT, NOT ``str.rstrip()`` (#7229). The
    rows generated over ``_CAPTURE_BLANK_CHARS`` below pin every code point the
    blank contract names; before the fix, ``marker + "\ufeff"`` was admitted.
    """
    from tortoise.sdk import _CAPTURE_BLANK_CHARS, _capture_truncation_marker
    blank_convos = (
        [{"role": "user", "content": "ok"}],
        [{"role": "user", "content": " "}],
        [{"role": None, "content": None}],
        [{"role": "user"}],                      # missing content key
        [{"role": "user", "content": " " * 5000}],  # the window cap, whitespace
        [{"role": "user", "content": 0}],         # str() = "0", below floor
        [{"role": "user", "content": "ab"}],      # 2 chars < floor
        # over-cap blanks: the clipped body must STILL read as blank
        [{"role": "user", "content": " " * 5001}],   # cap + 1
        [{"role": "user", "content": "\n" * 6000}],  # newlines survive the clip
        [{"role": "user", "content": "\t" * 6000}],  # tabs survive the clip
        # ⛔ A CLIENT-SUPPLIED MARKER LOOKALIKE — the row that isolates `_capture_gate_window`.
        # The rows above are ALSO covered by "a blank retention is not marked" (round 12), so with
        # only those, reverting the gate left this test GREEN (verified — the mutation survived).
        # A caller can paste marker-shaped text as CONTENT: the window does not clip it (it is
        # under the cap), so the marker is genuine text and only the gate's strip makes it read as
        # the nothing it is.
        [{"role": "user", "content": _capture_truncation_marker(5001)}],
        [{"role": "user", "content": _capture_truncation_marker(10 ** 9)}],
        # ⛔ AND THE ROWS THAT BIND THE GATE ON ITS OWN (#4897 review round 14). The lookalike
        # rows above are ALSO refused by "a turn with no content of its own yields no claims",
        # which round 14 added to `_session_llm_transcript` — so with only those, reverting the
        # gate survived a second mutation run. These three are NOT covered by that skip: each
        # clips to a body that holds no >=3-char SENTENCE, so without the gate's marker strip the
        # marker itself is the only sentence in the transcript and the conversation is admitted.
        # Grounded on measured behaviour, not reasoning: these four inputs are exactly the set
        # where the strip changes the verdict.
        [{"role": "user", "content": "X" + " " * 6000}],   # clipped body "X": 1 char
        [{"role": "user", "content": "  .  " * 2000}],     # clipped body of single dots
        [{"role": "user", "content": _capture_truncation_marker(5001) + " "}],
        # Every code point the blank contract names, appended AFTER the marker —
        # the shape that walked past a builtin right-strip (#7229).
        *[[{"role": "user", "content": _capture_truncation_marker(5001) + cp}]
          for cp in _CAPTURE_BLANK_CHARS],
    )
    for conv in blank_convos:
        res = sdk._capture_session(conv)
        assert res["ok"] is False, conv
        assert res["extraction_mode"] == "empty", conv
        assert res["turns"] == 0, conv
        assert any("empty" in e.lower() for e in res["errors"]), conv
    # floor boundary, non-blank side
    res = sdk._capture_session([{"role": "user", "content": "abc"}])
    assert res["ok"] is True and res["extraction_mode"] in ("llm:mock", "llm"), res


def test_capture_session_v2_failure_surfaces_errors(sdk, monkeypatch):
    """P1 (E2E-8 dead-key, DEFAULT v2 branch): turn points still land,
    errors surface, mode 'error' — never a silent extracted:0."""
    import tortoise.extractor_v2 as ev2
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(errors=["RuntimeError: provider returned 500"]))
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    assert res["extraction_mode"] == "error"
    assert res["extracted"] == 0
    assert res["points"] == []
    assert any("provider returned 500" in e for e in res["errors"])
    assert res["warnings"] == [], "failure carries errors, never warnings"
    proj = sdk._get_proj()
    turns = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN count(t)").result_set
    assert turns[0][0] == 3, "turn points must still land (documented partial)"
    events = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set
    assert events[0][0] == 1, "the capture attempt is recorded"


def test_capture_session_m2_failure_surfaces_errors(sdk, monkeypatch):
    """P1 (E2E-8 dead-key, M2 branch): same contract under
    TORTOISE_SESSION_EXTRACTOR=m2 with the duck-typed failing extractor."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _FailingSessionExtractor())
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    assert res["extraction_mode"] == "error"
    assert any("RuntimeError" in e and "500" in e for e in res["errors"])
    proj = sdk._get_proj()
    turns = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN count(t)").result_set
    assert turns[0][0] == 3, "turn points must still land"
    events = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set
    assert events[0][0] == 1, "the capture attempt is recorded"


def test_capture_session_partial_emission_ok_false_points_land(sdk, monkeypatch):
    """P1 (D2 contract note, M2 branch): extracted > 0 alongside ok=False —
    partial points ARE wired + eventId-stamped; extracted is never success."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _PartialFailingSessionExtractor())
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    assert res["extraction_mode"] == "error"
    assert res["extracted"] == len(res["points"]) >= 1
    assert any("RuntimeError" in e for e in res["errors"])
    assert res["warnings"] == [], "failure carries errors, never warnings"
    proj = sdk._get_proj()
    eid = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set
    assert len(eid) == 1
    wired = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) WHERE p.pointKind IS NULL "
        "RETURN count(p)", params={"sid": res["session_id"]}).result_set
    assert wired[0][0] == res["extracted"], "partial points must be CONTAINS-wired"
    unstamped = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.eventId <> $eid RETURN count(n)",
        params={"ids": [p["id"] for p in res["points"]], "eid": eid[0][0]}
    ).result_set
    assert unstamped[0][0] == 0, "partial points must carry the eventId"


def test_capture_session_zero_extraction_is_warning_not_failure(sdk, monkeypatch):
    """P1 (D6, M2 branch): completed run with no points → ok=True, mode
    'llm', additive warning — nothing extractable is not a failure."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    res = sdk._capture_session(
        [{"role": "user", "content": "the weather today is fine"}])
    assert res["ok"] is True
    assert res["extraction_mode"] == "llm"
    assert res["extracted"] == 0
    assert any("no points" in w for w in res["warnings"])
    assert res["errors"] == []


def test_capture_session_success_shape_consistent_with_graph(sdk):
    """P1: on ok=True the graph actually has the Event, every extracted
    point carries its eventId, and the turn stream matches the response."""
    res = sdk._capture_session(CONV)
    assert res["ok"] is True and res["errors"] == []
    proj = sdk._get_proj()
    eid = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set
    assert len(eid) == 1, "exactly one sessionCaptured Event on success"
    unstamped = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.eventId <> $eid RETURN count(n)",
        params={"ids": [p["id"] for p in res["points"]], "eid": eid[0][0]}
    ).result_set
    assert unstamped[0][0] == 0, "every extracted point carries the eventId"
    turns = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
        "RETURN count(t)", params={"sid": res["session_id"]}).result_set
    assert turns[0][0] == res["turns"], "graph turn count must match the response"


def test_capture_session_event_write_failure_keeps_structured_success(sdk, monkeypatch):
    """P1: create_event failure is non-fatal (#721) — structured success
    shape + additive warning + correct graph state (points present, no
    dangling eventId, Source eventId null, no references edge)."""
    def boom(*args, **kwargs):
        raise RuntimeError("falkordb down")
    monkeypatch.setattr(sdk, "_create_event", boom)
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert res["extraction_mode"] in ("llm:mock", "llm")
    assert any("Event" in w or "event" in w.lower() for w in res["warnings"]), res
    proj = sdk._get_proj()
    dangling = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.eventId IS NOT NULL RETURN count(n)",
        params={"ids": [p["id"] for p in res["points"]]}).result_set
    assert dangling[0][0] == 0, "no point may reference the failed Event"
    src = proj.g.query(
        "MATCH (s:Source {sourceKind:'agentSession'}) RETURN s.eventId").result_set
    assert src and src[0][0] is None, "Source must have no eventId when no Event landed"
    refs = proj.g.query(
        "MATCH (:Source)-[:references]->(:Event) RETURN count(*)").result_set
    assert refs[0][0] == 0, "no references edge when no Event landed"


def test_capture_session_event_write_no_id_warns(sdk, monkeypatch):
    """P1 (D4): create_event succeeding but returning a dict WITHOUT
    id/eventId silently skips stamping — must surface as an additive warning."""
    monkeypatch.setattr(sdk, "_create_event",
                        lambda *a, **kw: {"name": "no-id-event"})
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert any("Event" in w or "event" in w.lower() for w in res["warnings"]), res
    unstamped = sdk._get_proj().g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.eventId IS NOT NULL RETURN count(n)",
        params={"ids": [p["id"] for p in res["points"]]}).result_set
    assert unstamped[0][0] == 0, "no point may carry a dangling eventId"


def test_capture_session_stamping_failure_warns_and_leaves_points(sdk, monkeypatch):
    """P1 (D4): the eventId-stamping query failing (Event created, points
    unstamped) surfaces an additive warning under ok=True; the degraded graph
    state (Event present, points present, no dangling id) is asserted."""
    proj = sdk._get_proj()
    _raw = proj.g._g
    _real_query = _raw.query  # _GuardedGraph.query is a read-only slot method

    def _boom_stamp(query, **params):
        if "SET n.eventId=" in query:
            raise RuntimeError("stamping query failed")
        return _real_query(query, **params)

    monkeypatch.setattr(_raw, "query", _boom_stamp)
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    # #8501: the EVENT MINT and the provenance STAMP are separate halves now, so
    # this failure is reported as the stamp it is — the mint succeeded here.
    assert any("provenance stamp failed" in w for w in res["warnings"]), res
    unstamped = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.eventId IS NULL RETURN count(n)",
        params={"ids": [p["id"] for p in res["points"]]}).result_set
    assert unstamped[0][0] == res["extracted"], \
        "stamping failure leaves points present and unstamped (no dangling id)"


def test_capture_session_source_materialization_failure_warns(sdk, monkeypatch):
    """P1: _materialize_session_source failure is additive-warning, never a
    raw exception after partial writes (D4)."""
    def boom(*args, **kwargs):
        raise RuntimeError("source write failed")
    monkeypatch.setattr(sdk, "_materialize_session_source", boom)
    res = sdk._capture_session(CONV)
    assert res["ok"] is True, res
    assert any("Source" in w or "source" in w for w in res["warnings"]), res


def test_capture_session_two_warnings_sources_no_clobber(sdk, monkeypatch):
    """P1 (D7): two simultaneous degradations must BOTH surface — a clobbering
    `warnings = [...]` reassignment drops one and fails this test."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    monkeypatch.setattr(sdk, "_create_event",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("event down")))
    res = sdk._capture_session(
        [{"role": "user", "content": "the weather today is fine"}])
    joined = " | ".join(res["warnings"])
    assert "no points" in joined, res["warnings"]
    assert "Event" in joined or "event" in joined.lower(), res["warnings"]


def test_capture_session_recapture_never_clobbers_source_turn_id(sdk, monkeypatch):
    """E3 (#1529 note) + W5 Phase F (#2104): (a) turn-point source_turn_id
    survives re-capture (MERGE SET list excludes it); (b) eventId stamping
    touches only extracted points; (c) provenance identity per CAPTURE.

    W5 Phase F (#2104, SDK mirror replay parity): a re-capture of the SAME
    session_id is now the #1727 REPLAY (extraction_mode "replayed") — it
    re-MERGEs the Session + turn Points (0 new) and SKIPS extraction + mint,
    so it does NOT mint a second Event or duplicate claims. The M2 mock's
    time-ULID claim ids made a naive re-extract mint DUPLICATES (the leak
    the replay skip closes). Per-capture provenance is therefore asserted
    across two DIFFERENT sessions: each genuine capture's points share that
    capture's deterministic eventId, and the two sessions' eventIds differ."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    res1 = sdk._capture_session(CONV)
    sid = res1["session_id"]
    proj = sdk._get_proj()
    turn_id = f"{sid}_t0"
    proj.g.query(
        "MATCH (p:Point {id:$id}) SET p.source_turn_id='turn-42'",
        params={"id": turn_id})
    res2 = sdk._capture_session(CONV, session_id=sid)  # re-capture same session
    assert res2["extraction_mode"] == "replayed", res2
    assert res2["points"] == [], "replay must not re-extract (0 new claims)"
    rows = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.source_turn_id, p.eventId",
        params={"id": turn_id}).result_set
    assert rows and rows[0][0] == "turn-42", "re-capture must not clobber source_turn_id"
    assert rows[0][1] is None, "turn points carry no eventId (extracted only)"
    # Replay skipped the mint: ONE sessionCaptured Event for this session
    # (the deterministic id from the FIRST capture).
    evs = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set
    assert len(evs) == 1, f"replay must not mint a second Event: {evs}"
    # Per-capture provenance across DIFFERENT sessions: capture session B,
    # assert its claims share B's eventId and it differs from A's.
    res3 = sdk._capture_session(CONV)  # fresh session B
    evs_b = proj.g.query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId"
    ).result_set
    assert len(evs_b) == 2, "a second genuine capture mints its own Event"
    assert {ev[0] for ev in evs_b} != {ev[0] for ev in evs}, \
        "distinct sessions must carry distinct deterministic eventIds"
    for res in (res1, res3):
        stamped = proj.g.query(
            "MATCH (n:Point) WHERE n.id IN $ids RETURN collect(DISTINCT n.eventId)",
            params={"ids": [p["id"] for p in res["points"]]}).result_set[0][0]
        assert len(stamped) == 1, f"points of one capture share one eventId: {stamped}"


def test_recapture_shorter_conversation_deletes_orphaned_turns(sdk):
    """#1920: a shorter re-capture must DELETE the prior capture's
    higher-index turn Points.

    The turn store is keyed ``{session_id}_t{i}`` and written with MERGE, so
    re-capturing turn 1..4 of a 10-turn session left ``_t4.._t9`` in the
    graph, still ``CONTAINS``-wired to the Session, while ``s.turn_count``
    was overwritten with the new length — the stored count and the
    ``CONTAINS`` walk disagreed, and the stale turns stayed reachable from
    the session (and, for a journaled store, were resurrected by a rebuild:
    see ``test_recapture_shorter_does_not_resurrect_turns_on_rebuild``).

    The defect is the MERGE's *absence* of a delete half, not a wrong count:
    the invariant pinned here is that the Session's episodic ``CONTAINS``
    members are exactly the turn window of the LAST capture.

    This REVERSES the #1529 D3 pin (``..._pins_state``), which recorded the
    residue as the accepted state; #1920 is the owner decision that it is a
    defect, not a state to pin.
    """
    conv = [{"role": "user" if i % 2 == 0 else "assistant",
             "content": f"turn number {i}"} for i in range(10)]
    res = sdk._capture_session(conv)
    sid = res["session_id"]
    assert res["turns"] == 10
    proj = sdk._get_proj()

    def _wired() -> set[str]:
        return set(proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->"
            "(t:Point {pointKind:'event'}) RETURN collect(t.id)",
            params={"sid": sid}).result_set[0][0] or [])

    assert _wired() == {f"{sid}_t{i}" for i in range(10)}

    sdk._capture_session([{"role": "user", "content": "shorter re-capture"}],
                        session_id=sid)

    # Indicator 1: the stored turn_count and the CONTAINS walk agree.
    stored = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
        params={"sid": sid}).result_set[0][0]
    assert stored == 1, stored
    assert _wired() == {f"{sid}_t0"}, _wired()

    # Indicator 2: the orphaned turns are DELETED, not merely unlinked.
    for i in range(1, 10):
        n = proj.g.query("MATCH (t:Point {id:$id}) RETURN count(t)",
                         params={"id": f"{sid}_t{i}"}).result_set[0][0]
        assert n == 0, f"orphaned turn {sid}_t{i} must be deleted"


def test_recapture_prune_spares_claims_and_other_sessions(sdk):
    """#1920 scoping: the prune removes ONLY this session's own turn Points.

    The extraction lane CONTAINS-wires claim Points into the SAME :Session
    (they are not turns), and a sibling session's turns live in the same
    graph. A prune scoped on "everything CONTAINS-wired but not in the new
    window" would delete both.
    """
    res = sdk._capture_session(CONV)
    sid = res["session_id"]
    other = sdk._capture_session(CONV)["session_id"]
    proj = sdk._get_proj()

    wired = set(proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "RETURN collect(p.id)",
        params={"sid": sid}).result_set[0][0] or [])
    turn_ids = {f"{sid}_t{i}" for i in range(3)}
    claims = wired - turn_ids
    assert claims, f"premise: extraction CONTAINS-wires claims: {wired}"
    other_turns = {f"{other}_t{i}" for i in range(3)}

    sdk._capture_session([{"role": "user", "content": "shorter re-capture"}],
                        session_id=sid)

    survivors = set(proj.g.query(
        "MATCH (p:Point) WHERE p.id IN $ids RETURN collect(p.id)",
        params={"ids": sorted(claims)}).result_set[0][0] or [])
    assert survivors == claims, (
        f"the prune deleted extracted claims: {sorted(claims - survivors)}")
    for tid in sorted(other_turns):
        assert proj.g.query("MATCH (t:Point {id:$id}) RETURN count(t)",
                            params={"id": tid}).result_set[0][0] == 1, (
            f"the prune swept a sibling session's turn {tid}")


# ── #1532 P4: capture-path parity (window / role / quota / MITIGATES / id) ──

def test_capture_turn_window_truncates_content(sdk):
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _capture_truncation_marker,
        _capture_turn_window,
    )
    conv = [{"role": "user", "content": "x" * 6000}]
    out = _capture_turn_window(conv)
    assert len(out[0]["content"]) == 5000
    # #4897: the cut is VISIBLE — the body is the first 5,000-char-worth of
    # prefix plus a marker carrying the true length, never a bare `[:5000]`.
    assert out[0]["content"].endswith(_capture_truncation_marker(6000))
    assert out[0]["content"] != "x" * 5000
    assert _CAPTURE_TRUNCATION_SENTINEL in out[0]["content"]
    assert len(conv[0]["content"]) == 6000, "input list is never mutated"


def test_capture_turn_window_preserves_short_and_absent(sdk):
    from tortoise.sdk import _capture_turn_window
    conv = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": None},
            {"role": "user"}]                      # content key absent
    out = _capture_turn_window(conv)
    assert out[0]["content"] == "hi"
    assert out[1]["content"] == ""                  # None -> "" (store-loop parity)
    assert out[2]["content"] == ""


def test_capture_turn_window_idempotent_when_pre_truncated(sdk):
    """#1532 D1: running the window over an already-windowed conversation is
    a no-op — the SDK loop's clip and the extraction call can both apply
    it without double-truncating."""
    from tortoise.sdk import _capture_turn_window
    conv = [{"role": "user", "content": "y" * 5000}]
    out = _capture_turn_window(conv)
    assert out[0]["content"] == "y" * 5000


def test_shared_extraction_window_blanks_a_clipped_turn_with_nothing_to_say():
    """#6246: the #4897 marker-only invariant is enforced at ONE SHARED point.

    The invariant — "a turn with no extractable content of its own yields no
    claims" — used to live only inside ``_session_llm_transcript`` (the m2
    lane). The DEFAULT lane is ``_extract_session_v2`` ->
    ``extractor_v2._edus_from_conversation``, which keeps any turn with truthy
    content, so a clipped turn whose readable body was a lone ``X`` was
    submitted as a v2 EDU while the m2 lane dropped it: the SAME conversation
    was clean on one lane and not on the other.

    Pinned at the INPUT UNIT both lanes share — no DB, no provider, no LLM.
    Mutation: drop the ``_extractable_sentences`` check in
    ``_capture_extraction_window`` and the two blank turns reappear as EDUs
    while the m2 lane still drops them.
    """
    from tortoise.extractor_v2 import _edus_from_conversation
    from tortoise.sdk import (
        _capture_extraction_window,
        _capture_turn_window,
        _redact_turn_contents,
        _session_llm_transcript,
    )

    mixed = [
        {"role": "user",
         "content": "I think the auth dead-end is the top issue."},
        # 10,000 chars flattening to lone dots — no >=3-char sentence
        {"role": "user", "content": "  .  " * 2000},
        # 6,001 chars whose readable body is the single char "X"
        {"role": "user", "content": "X" + " " * 6000},
    ]

    # The STORED view (what the turn Points hold) is clipped, NOT blanked —
    # only the extraction input is blanked.
    stored = _capture_turn_window(mixed)
    assert stored[1]["content"].strip() and stored[2]["content"].strip()

    extract = _capture_extraction_window(mixed)
    assert len(extract) == len(mixed), "the turn list must not be renumbered"
    assert [t["content"] for t in extract] == [mixed[0]["content"], "", ""]

    # LANE 1 — the m2 transcript and the Source summary.
    transcript, _est = _session_llm_transcript(extract)
    assert transcript == "User: I think the auth dead-end is the top issue."

    # LANE 2 — the default v2 EDU list. Same input, same verdict.
    edus = _edus_from_conversation(_redact_turn_contents(extract)[0])
    assert [e["index"] for e in edus] == [0], (
        f"a clipped turn with nothing to say produced a v2 EDU: {edus}")
    assert all(e["text"].strip() for e in edus)

    # NARROW BY CONSTRUCTION: an ordinary unmarked short turn is untouched —
    # this must not become "drop every sentence-less turn from v2".
    short = _capture_extraction_window([{"role": "user", "content": "ok"}])
    assert short[0]["content"] == "ok"
    # A clipped turn that DOES have a sentence keeps its content verbatim.
    kept = _capture_extraction_window(
        [{"role": "user", "content": "a real sentence here. " + " pad" * 1500}])
    assert kept[0]["content"].startswith("a real sentence here. ")


def test_capture_session_hands_both_lanes_the_shared_extraction_window(
        sdk, monkeypatch):
    """#6246 — the WIRING, not just the helper.

    The helper test above would still pass if nobody called
    ``_capture_extraction_window``. This drives the DEFAULT lane's real entry
    point and captures the conversation ``_extract_session_v2`` actually
    receives, so deleting the one call site reds this test (and the STORED
    turn keeps its clipped text — plus, since #4897, the marker that makes the
    cut visible; see the stored assertion below).
    """
    from tortoise import sdk as sdk_mod
    seen: list = []

    def spy(self, conversation, session_id, now, master=None, **_kw):
        seen.append([t["content"] for t in conversation])
        return [], {"provider": None, "route": None, "failover_used": False,
                    "errors": [], "warnings": [], "mode": "llm", "stats": {}}

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", spy)
    mixed = [
        {"role": "user",
         "content": "I think the auth dead-end is the top issue."},
        {"role": "user", "content": "X" + " " * 6000},
    ]
    sdk._capture_session(mixed, session_id="sess-6246-wiring")

    assert seen, "the v2 lane was never reached"
    assert len(seen[0]) == 2, "the turn list was renumbered, not blanked"
    assert seen[0][0] == "I think the auth dead-end is the top issue."
    assert seen[0][1] == "", (
        f"a clipped turn with nothing to say reached the v2 lane: {seen[0][1]!r}")

    # The EXTRACTION window must not reach the store: turn 1 keeps its clipped
    # 5,000 chars. Since #4897 that clip CARRIES the cut marker, so this asserts
    # the clipped-and-marked shape rather than the bare ``content[:cap]`` this
    # line asked for before the marker existed — the two issues share this input
    # shape and disagreed about it (main #6246 expected an unmarked clip; the
    # #4897 contract is that a cut is never silent).
    from tortoise.sdk import _CAPTURE_TURN_CAP

    rows = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content ORDER BY t.id",
    ).result_set
    stored = rows[1][0]
    assert stored.startswith("[user] X"), stored
    assert _TRUNCATION_SENTINEL in stored, (
        f"the stored turn lost the #4897 cut marker: {stored!r}")
    assert len(stored) == len("[user] ") + _CAPTURE_TURN_CAP, (
        "the marker must live INSIDE the window, so a re-applied cap cannot "
        "cut it off")


# ── #4897: a cut turn is MARKED, never silently shortened ──────────────────
#
# The READER's contract, stated as a literal rather than imported: this is what
# a consumer of a stored turn matches on, and the assertion must be able to fail
# on a tree where the writer emits no marker — importing the SDK sentinel here
# would turn a missing marker into a collection error instead of a failed
# assertion. `test_the_test_sentinel_literal_matches_the_sdk_contract` pins it
# to the SDK so this copy cannot drift.
_TRUNCATION_SENTINEL = "…[truncated:"


def test_the_test_sentinel_literal_matches_the_sdk_contract():
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL
    assert _TRUNCATION_SENTINEL == _CAPTURE_TRUNCATION_SENTINEL


def test_clip_capture_turn_content_marks_only_an_actual_cut():
    """A turn that FITS is complete and must never be marked; only a real cut
    marks, and the marker carries the true length (#4897)."""
    from tortoise.sdk import _CAPTURE_TURN_CAP, _clip_capture_turn_content
    cap = _CAPTURE_TURN_CAP
    for n in (0, 1, cap - 1, cap):
        content = "a" * n
        assert _clip_capture_turn_content(content) == content, (
            f"a {n}-char turn fits the cap and must be returned verbatim")
        assert _TRUNCATION_SENTINEL not in _clip_capture_turn_content(content), (
            "only an ACTUAL cut is truncation — cap is complete, not cut")

    over = cap + 1
    clipped = _clip_capture_turn_content("a" * over)
    assert len(clipped) == cap, "a clipped turn fills the window exactly"
    assert clipped.startswith("a" * 10)
    assert clipped.endswith(
        f" {_TRUNCATION_SENTINEL} original length {over} chars]")
    assert f"original length {over}" in clipped

    # STABLE under re-application: the server re-applies the window to the
    # stored body, and the clip reserved the marker inside the cap, so the
    # second application is a true no-op (this is what keeps the marker alive).
    assert _clip_capture_turn_content(clipped) == clipped


def test_clip_capture_turn_content_cuts_mid_word_without_splitting_a_character():
    from tortoise.sdk import _CAPTURE_TURN_CAP, _clip_capture_turn_content
    cap = _CAPTURE_TURN_CAP
    # The cut lands MID-WORD: the marker is what makes that visible.
    content = "design " * 1000                       # 7000 chars
    clipped = _clip_capture_turn_content(content)
    assert _TRUNCATION_SENTINEL in clipped
    assert f"original length {len(content)}" in clipped
    body = clipped[: clipped.index(_TRUNCATION_SENTINEL) - 1]
    assert content.startswith(body), "the body must be a prefix of the turn"

    # A multi-byte character straddling the cut: code-point slicing cannot
    # produce a lone surrogate, and the count is CODE POINTS (matching the
    # server's len()), so the recorded length is the true character count.
    emoji = "\U0001f600" * 6000
    clipped = _clip_capture_turn_content(emoji)
    assert len(clipped) == cap
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in clipped), \
        "a cut must never split a character into a lone surrogate"
    assert _TRUNCATION_SENTINEL in clipped
    assert f"original length {len(emoji)}" in clipped


def test_capture_stores_a_truncation_marker_with_the_true_length(sdk):
    """#4897 END-TO-END: capture -> store -> read-back.

    A turn over the cap used to be stored as ``content[:cap]`` — invisible in
    the graph, so a reader could not tell a complete turn from a cut one. It
    must now be stored with a marker carrying the TRUE length. On unmodified
    ``main`` this test fails on the ``_TRUNCATION_SENTINEL in body`` assertion
    (no marker exists), which is exactly the silence the issue is about.
    """
    from tortoise.sdk import _CAPTURE_TURN_CAP
    content = "design discussion " * 500   # several times the cap, see the assert
    assert len(content) > _CAPTURE_TURN_CAP
    sdk._capture_session([{"role": "user", "content": content}])
    stored = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
    ).result_set[0][0]
    assert stored.startswith("[user] ")
    body = stored[len("[user] "):]
    assert _TRUNCATION_SENTINEL in body, (
        "a cut turn reached storage with NO marker — the silent truncation "
        "#4897 is about is still present")
    assert f"original length {len(content)}" in body, (
        "the marker must record the turn's TRUE length, not the window width")
    assert len(body) == _CAPTURE_TURN_CAP, (
        "the marker must live INSIDE the window, so the server's re-application "
        "of the cap cannot cut it off")
    assert content.startswith(body[: body.index(_TRUNCATION_SENTINEL) - 1]), \
        "the stored body must be the turn's own prefix"


def test_an_expanding_redaction_reports_the_true_pre_redaction_length(sdk):
    """#4897 P1: the marker's length is the PRE-redaction turn, not the scrubbed one.

    ``_capture_turn_window`` clips first, so its marker carries the turn's TRUE
    length. #4911 then replaces a credential — and ``aws_access_key_id`` (20
    chars) is SHORTER than its ``[REDACTED:aws_access_key_id]`` marker (28), an
    EXPANDING redaction, so the already-windowed body grows past the cap.
    Re-clipping that grown body (the pre-fix ``_capture_turn_texts``) re-derived
    "original length" from the SCRUBBED string, so the store claimed 5,008 for a
    6,927-char turn (the review's reproduction). A SHRINKING credential — the
    only shape the old composition test used — made the re-clip a no-op and hid
    the defect.
    """
    from tortoise.sdk import (
        _CAPTURE_TURN_CAP,
        _capture_turn_window,
        _redact_turn_contents,
    )
    key = "AKIA" + "ABCDEFGHIJKLMNOP"          # aws_access_key_id, 20 chars
    content = "y" * 4900 + " " + key + " tail " + "z" * 2000
    assert len(content) == 6927 > _CAPTURE_TURN_CAP
    sdk._capture_session([{"role": "user", "content": content}])
    stored = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
    ).result_set[0][0]
    assert key not in stored, "the credential must still be redacted (#4911)"
    assert "[REDACTED:aws_access_key_id]" in stored
    assert _TRUNCATION_SENTINEL in stored, "the cut must still be marked"
    assert f"original length {len(content)}" in stored, (
        "the marker reports a POST-redaction length — the pre-redaction turn "
        "length is the only honest value")
    # The post-redaction size is exactly what the pre-fix re-clip wrote into the
    # marker. Prove this fixture exercises that case and that the false total is
    # not what the node now reports.
    redacted, _counts = _redact_turn_contents(
        _capture_turn_window([{"role": "user", "content": content}]))
    scrubbed_len = len(redacted[0]["content"])
    assert scrubbed_len > _CAPTURE_TURN_CAP, (
        "this fixture must exercise an EXPANDING redaction, or it proves "
        "nothing")
    assert f"original length {scrubbed_len} chars]" not in stored, (
        "the false post-redaction total is still being written")


def test_an_expanding_redaction_keeps_stored_and_extraction_markers_in_parity():
    """#721 parity must hold WITH a credential — the case the marker is for.

    The stored node and the extraction transcript are built from the SAME window
    and the SAME scrub, so their markers must report the SAME true length. The
    pre-fix re-clip gave the NODE the scrubbed length while the transcript still
    carried the window's true length, so the two disagreed exactly when the
    marker mattered. The existing parity test used NO credential, which made its
    claim vacuously true.
    """
    from tortoise.sdk import (
        _capture_turn_texts,
        _capture_turn_window,
        _redact_turn_contents,
        _session_llm_transcript,
    )
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    content = "y" * 4900 + " " + key + " tail " + "z" * 2000
    windowed = _capture_turn_window([{"role": "user", "content": content}])
    # The extraction leg builds its transcript from the SCRUBBED window —
    # ``_extract_session_llm`` and ``_materialize_session_source`` both do this.
    redacted, _counts = _redact_turn_contents(windowed)
    transcript, _est = _session_llm_transcript(redacted)
    stored = _capture_turn_texts(windowed)[0]
    assert stored == "[user] " + redacted[0]["content"], (
        "the stored turn and the scrubbed window the transcript is built from "
        "must be the same text")
    assert f"original length {len(content)}" in transcript
    assert f"original length {len(content)}" in stored


def test_a_complete_turn_with_an_expanding_credential_is_not_falsely_marked(sdk):
    """A turn AT the cap is COMPLETE; an expanding redaction must not mark it.

    The pre-fix re-clip turned a complete 5,000-char turn into a marked one as
    soon as a credential expanded it past the cap, and recorded the
    post-redaction length as the "original". The redaction markup is a
    replacement, not recovered conversation, so the body may exceed the cap and
    NO truncation marker is written.
    """
    from tortoise.sdk import _CAPTURE_TURN_CAP
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    prefix = "My AWS key is " + key + " and the rest is filler. "
    content = prefix + "y" * (_CAPTURE_TURN_CAP - len(prefix))
    assert len(content) == _CAPTURE_TURN_CAP, "the turn must be exactly at the cap"
    sdk._capture_session([{"role": "user", "content": content}])
    stored = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
    ).result_set[0][0]
    assert "[REDACTED:aws_access_key_id]" in stored
    assert _TRUNCATION_SENTINEL not in stored, (
        "a complete turn was marked as truncated only because the redaction "
        "replacement is longer than the value it replaced")
    body = stored[len("[user] "):]
    assert len(body) == _CAPTURE_TURN_CAP + (
        len("[REDACTED:aws_access_key_id]") - len(key)), (
        "the body is the complete turn plus the redaction markup — no "
        "conversation was dropped to pay for it")


def test_capture_extraction_input_and_stored_turn_agree_with_the_marker(
        sdk, monkeypatch):
    """#721 stored-source parity survives the marker: the LLM sees the SAME
    marked window the node stores — the marker is a phrase with a home in the
    stored turn, so nothing the model reads is absent from storage."""
    from tortoise import sdk as sdk_mod
    from tortoise.sdk import _CAPTURE_TURN_CAP
    seen: list = []
    orig = sdk_mod.TortoiseSDK._extract_session_v2

    def spy(self, conversation, session_id, now, **_kw):
        # **_kw: the seam grew `#15700`'s `document_fingerprint`; the spy grades
        # the CONVERSATION window, which the keyword does not touch.
        seen.append([t["content"] for t in conversation])
        return orig(self, conversation, session_id, now, **_kw)

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", spy)
    content = "reasoning about the storage redesign. " * 400   # far past the cap
    assert len(content) > _CAPTURE_TURN_CAP
    sdk._capture_session([{"role": "user", "content": content}])
    stored = sdk._get_proj().g.query(
        "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
    ).result_set[0][0]
    assert seen and len(seen[0]) == 1
    assert stored == "[user] " + seen[0][0], (
        "the extraction input and the stored turn must be the same marked text")
    assert _TRUNCATION_SENTINEL in seen[0][0], (
        "the LLM must be told the turn was cut — otherwise it reasons about a "
        "sentence whose ending was deleted")


def test_the_marker_survives_the_servers_cap_reapplication():
    """(#4897 review) ``_capture_turn_texts`` is REDACTION-ONLY: it must NOT
    re-apply the cap to the stored body.

    ⛔ The cap has ONE owner (``_capture_turn_window``), so re-windowing a
    marked turn is a no-op and a redaction that EXPANDS the body past the cap
    must survive intact. A re-clip at the stored-text sink would take
    ``content[:cap]`` of the scrubbed text and destroy the marker the window
    appended at the cut.

    (The earlier version of this test asserted the same property with a fixture
    exactly AT the cap, where any re-clip is a no-op — it could not fail. The
    fixture now expands, so the assertion binds.)
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_texts,
        _capture_turn_window,
    )
    # 400 x 21 chars (4 + 16 + 1) = 8,400, clipped to the cap; the 20-char AWS keys inside
    # the stored window each expand to a 28-char marker, pushing it past the cap.
    content = ("AKIA" + "ABCDEFGHIJKLMNOP" + " ") * 400
    once = _capture_turn_window([{"role": "user", "content": content}])
    assert len(once[0]["content"]) == _CAPTURE_TURN_CAP, "the window owns the cap"
    assert _CAPTURE_TRUNCATION_SENTINEL in once[0]["content"]
    twice = _capture_turn_window([dict(t) for t in once])
    assert twice == once, "a re-applied window must not change the marked turn"
    stored = _capture_turn_texts(once)[0]
    assert stored != "[user] " + once[0]["content"], (
        "the fixture must actually EXPAND on scrubbing, or nothing is bound")
    assert _CAPTURE_TRUNCATION_SENTINEL in stored, (
        "the stored-text sink is redaction-only and must not re-clip — a re-clip "
        "here truncates the scrubbed body and loses the marker")
    assert stored.endswith(
        f" {_CAPTURE_TRUNCATION_SENTINEL} original length {len(content)} chars]"), \
        "the marker must survive the stored-text re-application"


def test_normalize_turn_role_matches_sdk_loop(sdk):
    from tortoise.sdk import _normalize_turn_role
    assert _normalize_turn_role("user") == "user"
    assert _normalize_turn_role(None) == "unknown"
    assert _normalize_turn_role(123) == "123"
    assert _normalize_turn_role({"a": 1}) == "{'a': 1}"
    assert _normalize_turn_role(False) == "False"   # falsy non-string, not swallowed


def test_capture_extraction_input_is_stored_window(sdk, monkeypatch):
    """#1532 D1: the extraction call receives the truncated conversation —
    a phrase past the 5000-char cut must not reach the LLM (v2's
    _edus_from_conversation uses RAW content, so the capture loop must
    pre-window before the extraction call)."""
    from tortoise import sdk as sdk_mod
    seen: list = []
    orig = sdk_mod.TortoiseSDK._extract_session_v2

    def spy(self, conversation, session_id, now, **_kw):
        # **_kw: the seam grew `#15700`'s `document_fingerprint`; the spy grades
        # the CONVERSATION window, which the keyword does not touch.
        seen.append([t["content"] for t in conversation])
        return orig(self, conversation, session_id, now, **_kw)

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", spy)

    content = ("plain filler text without triggers. " * 200) + "evidence suggests the fix landed."
    assert len(content) > 5000
    sdk._capture_session([{"role": "user", "content": content}])
    assert seen and all(len(c) <= 5000 for c in seen[0]), \
        "extraction input must be the stored window"


def test_extraction_estimate_v2_shape(sdk):
    from tortoise.sdk import _session_extraction_estimate
    conv = [{"role": "user", "content": "one. two. three."}]  # 3 sentences
    m2 = _session_extraction_estimate(conv, extractor="m2")
    v2 = _session_extraction_estimate(conv, extractor="v2")
    assert m2 == 6          # 3 sentences * 2 (points + operators)
    assert v2 == 9          # 3 * 3 (points + operators + entities/events)
    assert v2 > m2


def test_extraction_estimate_default_is_v2(sdk, monkeypatch):
    monkeypatch.delenv("TORTOISE_EXTRACTOR", raising=False)
    from tortoise.sdk import _session_extraction_estimate
    conv = [{"role": "user", "content": "one. two."}]
    assert _session_extraction_estimate(conv) == 6  # v2 default (2 sentences * 3)


def test_extraction_estimate_legacy_alias(sdk, monkeypatch):
    """#1532 D4: the deprecated-compat name resolves to the same v2-aware
    estimator — pre-migration callers keep working."""
    from tortoise.sdk import _session_extraction_estimate, _session_llm_extraction_estimate
    conv = [{"role": "user", "content": "one. two. three."}]
    assert _session_llm_extraction_estimate(conv) == \
        _session_extraction_estimate(conv)


def test_extraction_estimate_is_taken_over_the_stored_window(sdk):
    """M5 (#4897 round 2): the estimate must window its OWN input.

    ``_session_llm_transcript`` no longer clips (the true total is decided once,
    on pre-redaction text), so ``_session_extraction_estimate`` windows before
    calling it. Without that compensating window a raw caller's estimate counts
    sentences the extractor never receives — this fixture makes the raw and
    windowed sentence counts differ, so removing the window reds it.
    """
    from tortoise.sdk import (
        _capture_turn_window,
        _session_extraction_estimate,
        _session_llm_transcript,
    )
    content = "one. " + "x" * 4900 + " extra." * 120
    raw = [{"role": "user", "content": content}]
    assert len(content) > 5000
    windowed = _capture_turn_window(raw)
    assert _session_llm_transcript(windowed)[1] < _session_llm_transcript(raw)[1], (
        "this fixture must discriminate: the tail sentences are past the cut")
    assert _session_extraction_estimate(raw) == \
        _session_extraction_estimate(windowed), (
        "the raw estimate counted sentences the stored window never receives")


def test_capture_turn_texts_preserves_the_windowing_bound():
    """M4 (#4897 round 5): the stored-text sink REQUIRES a windowed conversation.

    ``_capture_turn_texts_with_redactions`` no longer windows and no longer
    clips: it is REDACTION-ONLY, and ``_capture_turn_window`` is the sole owner
    of the cap (#4897 round 5 — clipping here is the two-jobs defect that five
    review rounds could not patch away).

    The round-2 version of this test asserted that a RAW caller of this sink was
    bounded. That is a guarantee the code deliberately no longer has, so it is
    narrowed here to what IS true: the entry-point window bounds a raw over-cap
    conversation, MARKED, and the sink preserves that bound and its TRUE marker
    for a caller that follows the contract (production always passes
    ``windowed``). The raw-caller contract is pinned separately by
    ``test_the_redactor_is_redaction_only_and_never_clips``.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_texts_with_redactions,
        _capture_turn_window,
    )
    content = "x" * (_CAPTURE_TURN_CAP + 1000)
    windowed = _capture_turn_window([{"role": "user", "content": content}])
    texts, _counts = _capture_turn_texts_with_redactions(windowed)
    body = texts[0][len("[user] "):]
    assert len(body) <= _CAPTURE_TURN_CAP, (
        "the stored-text sink re-clipped, or the window failed to bound the "
        "raw over-cap turn")
    assert _CAPTURE_TRUNCATION_SENTINEL in body, (
        "a raw over-cap turn was stored with NO marker")
    assert f"original length {len(content)} chars]" in body, (
        "the marker must carry the RAW turn's true pre-redaction length")


def test_a_caller_supplied_marker_cannot_defeat_the_cap():
    """#4897 round-3 P1 / round 5: a marker-shaped tail is NOT proof of a clip.

    The round-3 guard tried to fix this by deciding the clip on the marker-FREE
    body inside the redactor — which is what forced the redactor to do two jobs.
    Round 5 removes the tension structurally: the WINDOW owns the cap and tests
    the TOTAL length (markers never exempt a body), and the redactor does not
    clip at all. So a client appending a marker to an unbounded body still
    cannot store it whole (reproduced: a 2,000,000-char body), and a bare-
    sentinel tail produces a marker with the length actually seen — never a
    marker with NO total and never the caller's claim.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_texts_with_redactions,
        _capture_turn_window,
    )
    body_text = "A" * 2_000_000
    for tail, label in (
        (f"{_CAPTURE_TRUNCATION_SENTINEL} original length 1 chars]",
         "lying total"),
        (_CAPTURE_TRUNCATION_SENTINEL, "bare sentinel, no total"),
    ):
        content = body_text + tail
        windowed = _capture_turn_window([{"role": "user", "content": content}])
        texts, _counts = _capture_turn_texts_with_redactions(windowed)
        body = texts[0][len("[user] "):]
        assert len(body) <= _CAPTURE_TURN_CAP, (
            f"{label}: a caller-supplied marker defeated the cap — got "
            f"{len(body)} chars")
        assert _CAPTURE_TRUNCATION_SENTINEL in body, label
        assert f"original length {len(content)} chars]" in body, (
            f"{label}: the marker must carry the length actually seen, not the "
            "caller's claim (or no total at all)")
        assert "original length 1 chars]" not in body, (
            f"{label}: the caller's claim survived as the recorded total")
    # Control: the bound is the same one the no-marker raw caller already got.
    control, _c = _capture_turn_texts_with_redactions(
        _capture_turn_window([{"role": "user", "content": body_text}]))
    assert len(control[0][len("[user] "):]) <= _CAPTURE_TURN_CAP


def test_extract_session_llm_windows_a_raw_over_cap_conversation(
        sdk, monkeypatch):
    """#4897 round-2 P3: the M2 seam windows its own input.

    The transcript contract now requires the WINDOWED conversation; a direct
    caller must not feed the extractor and the blank-gate an unclipped body.
    Production already passes ``windowed`` (a no-op), so this pins the raw
    caller's path.
    """
    from tortoise import sdk as sdk_mod
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, _CAPTURE_TURN_CAP
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    seen: list = []
    real = sdk_mod._session_llm_transcript

    def spy(conversation):
        seen.append([t["content"] for t in conversation])
        return real(conversation)

    monkeypatch.setattr(sdk_mod, "_session_llm_transcript", spy)
    content = "x" * (_CAPTURE_TURN_CAP + 3000)
    sdk._extract_session_llm(
        [{"role": "user", "content": content}], "sess_p3_win",
        "2026-08-20T00:00:00+00:00")
    assert seen, "the transcript builder was never called"
    assert all(len(c) <= _CAPTURE_TURN_CAP for c in seen[0]), (
        "the M2 extractor received an unclipped body from a raw caller")
    # ⛔ The GATE and the EXTRACTOR build the transcript SEPARATELY now (#4897 review round 12):
    # the gate needs the marker STRIPPED (a blank past-cap turn must read as blank), the extractor
    # needs it KEPT (it is the evidence of what was cut). So the marker is no longer on the FIRST
    # call — asserting `seen[0]` made this test bind the gate's call instead of the extractor's.
    assert any(_CAPTURE_TRUNCATION_SENTINEL in c[0] for c in seen if c), (
        "the extractor must see the cut marked — the marker is the evidence of what was removed")
    assert all(len(c) <= _CAPTURE_TURN_CAP for call in seen for c in call), (
        "EVERY builder call must receive a clipped body, gate included")


def test_extract_session_llm_refuses_a_marker_only_conversation(sdk, monkeypatch):
    """#4897 round-13 P2: the M2 seam's OWN empty guard reads the STRIPPED window.

    Round 12 routed this defence-in-depth guard through ``_capture_gate_window``
    but pinned only the transcript's clipping, so reverting the gate left the
    whole pinned selection green — mutation (d) SURVIVED the round-13 review.
    Reverting it is NOT a no-op: read against the MARKED window, a conversation
    whose entire content is a marker lookalike is non-blank, the guard passes,
    and the v1 extractor turns the marker into a Point whose whole content is
    synthetic.

    ⛔ ROUND 14 NOTE: this test no longer isolates the gate. Round 14 added "a
    turn with no content of its own yields no claims" to
    ``_session_llm_transcript``, which refuses these exact lookalikes on its own
    — so reverting the gate now leaves THIS test green (re-measured: it does).
    The gate's binding pin is
    ``test_the_gate_strips_a_lookalike_with_trailing_whitespace``, whose
    trailing space defeats that skip. This test is kept because it pins the
    END-TO-END behaviour of the seam, which is what a reader cares about.

    The extractor is monkeypatched to one that yields NO points, and THAT is
    what makes this pin selective: a gate that fails to fire lands in
    ``mode='llm'`` with a 'no points' warning, while a gate that fires returns
    ``mode='empty'``. Asserting only ``extracted == []`` would pass either way.
    """
    from tortoise.sdk import _capture_truncation_marker
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    for lookalike in (_capture_truncation_marker(5001),
                      _capture_truncation_marker(10 ** 9)):
        extracted, meta = sdk._extract_session_llm(
            [{"role": "user", "content": lookalike}],
            "sess_r13", "2026-08-20T00:00:00+00:00")
        assert meta["mode"] == "empty", (lookalike, meta)
        assert extracted == []
        assert any("empty" in e.lower() for e in meta["errors"]), meta

    # The strip takes only the MARKER: a turn with real content past the cap still
    # extracts, so the guard cannot be satisfied by refusing everything long.
    _extracted, admitted = sdk._extract_session_llm(
        [{"role": "user", "content": "x" * 6000}],
        "sess_r13b", "2026-08-20T00:00:00+00:00")
    assert admitted["mode"] == "llm", admitted


def test_the_gate_strips_a_lookalike_with_trailing_whitespace(sdk, monkeypatch):
    """#4897 round-13 P3: a marker lookalike followed by a space is still one.

    ``_split_truncation_marker`` recognises the marker only as the EXACT tail, so
    ``marker + " "`` escaped the gate's strip and was admitted as a non-blank
    turn holding nothing but marker text — the docstring's fail-closed claim was
    one character wide. Right-stripping before the split closes it, and only in
    the fail-closed direction.

    ⛔ THIS IS THE TEST THAT BINDS THE ``_extract_session_llm`` GATE (#4897 review
    round 14). The trailing space defeats round 14's "a turn with no content
    yields no claims" skip in ``_session_llm_transcript``, because
    ``_split_truncation_marker`` recognises a marker only as the EXACT tail — so
    this is the one input where the gate's strip, and nothing else, decides the
    verdict. Verified: reverting the gate reddens this test.
    """
    from tortoise.sdk import _capture_truncation_marker
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _EmptyOutputExtractor())
    for suffix in (" ", "\n", "\t  "):
        extracted, meta = sdk._extract_session_llm(
            [{"role": "user", "content": _capture_truncation_marker(5001) + suffix}],
            "sess_r13c", "2026-08-20T00:00:00+00:00")
        assert meta["mode"] == "empty", (suffix, meta)
        assert extracted == []


def test_a_blank_over_cap_turn_is_not_marked(sdk):
    """A blank past-cap turn stores NO synthetic marker (#4897 review round 12).

    The marker means "there is more", and for a whitespace-only retention that is
    misleading: the window holds nothing, so the marker is the ONLY text the turn
    carries. It mattered in a MIXED conversation — the entry gates refuse an
    all-blank one, so a real turn plus a blank over-cap turn was ADMITTED and the
    blank turn was stored as a marker-only turn, which the v1 extractor then turned
    into a Point whose whole content was synthetic (reproduced in review).

    REDs on restoring the unconditional marker: the stored turn then contains
    ``truncated:`` and a marker-only turn exists again.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _clip_capture_turn_content,
    )
    # At the helper level, both directions.
    blank = _clip_capture_turn_content(" " * (_CAPTURE_TURN_CAP + 1000), _CAPTURE_TURN_CAP)
    assert _CAPTURE_TRUNCATION_SENTINEL not in blank, (
        f"a blank retention must not be marked; got {blank[-60:]!r}")
    real = _clip_capture_turn_content("hello " * 2000, _CAPTURE_TURN_CAP)
    assert _CAPTURE_TRUNCATION_SENTINEL in real, (
        "a turn with REAL content past the cap must still be marked")
    assert len(real) == _CAPTURE_TURN_CAP

    # ⛔ AND REAL CONTENT IN THE RESERVED BAND MUST NOT BE DROPPED SILENTLY
    # (#4897 review round 13, P1). Round 12 tested ``content[:cap - len(marker)]``
    # — the width left after reserving the marker — while RETURNING
    # ``content[:cap]``, so a turn whose only non-whitespace sat in that 41-char
    # band came back UNMARKED and 971 real characters were lost with no signal.
    # The marker must be present whenever ANY retained character is
    # non-whitespace, so the test is deliberately built on the band: the first
    # 4,960 characters are spaces and the real content begins inside it.
    band = " " * (_CAPTURE_TURN_CAP - 40) + "REALCONTENT" + "x" * 1000
    banded = _clip_capture_turn_content(band, _CAPTURE_TURN_CAP)
    assert _CAPTURE_TRUNCATION_SENTINEL in banded, (
        "content in the marker-reserved band must not be cut silently; got "
        f"{banded[-60:]!r}")
    assert len(banded) == _CAPTURE_TURN_CAP

    # And end to end: a mixed conversation stores no synthetic marker.
    sdk._capture_session(
        [{"role": "user", "content": "real content here"},
         {"role": "user", "content": " " * 6000}],
        session_id="sess-4897-blank-marker")
    stored = [
        row[0]
        for row in sdk._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
        ).result_set
    ]
    assert stored, "the real turn must still be stored"
    assert not any(_CAPTURE_TRUNCATION_SENTINEL in (row or "") for row in stored), (
        f"no marker-only turn may be stored: {stored}")


def test_content_past_the_cap_is_marked_not_dropped(sdk):
    """#4897 round-14 P1: text PAST the cap must never be dropped unmarked.

    The round-13 predicate tested ``content[:cap]``, so a turn whose entire
    retained slice was whitespace while its real text sat PAST the cap came back
    UNMARKED — ``" " * 5000 + "REALCONTENT"`` returned ``" " * 5000`` and the
    word was silently gone. That is the mid-word cut #4897 exists to end, so the
    predicate is now on the whole content.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _clip_capture_turn_content,
    )
    content = " " * _CAPTURE_TURN_CAP + "REALCONTENT"
    out = _clip_capture_turn_content(content, _CAPTURE_TURN_CAP)
    assert _CAPTURE_TRUNCATION_SENTINEL in out, (
        f"content past the cap must not be dropped unmarked; got {out[-60:]!r}")
    assert len(out) == _CAPTURE_TURN_CAP

    sdk._capture_session(
        [{"role": "user", "content": "real content here"},
         {"role": "user", "content": content}],
        session_id="sess-4897-past-cap")
    stored = [
        row[0]
        for row in sdk._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
        ).result_set
    ]
    assert len(stored) == 2, f"both turns must be stored: {stored}"
    assert any(_CAPTURE_TRUNCATION_SENTINEL in (row or "") for row in stored), (
        f"the over-cap turn must be marked: {stored}")


def test_a_marker_only_turn_yields_no_claim(sdk, monkeypatch):
    """#4897 round-14 P1: the marker is EVIDENCE, never a CLAIM.

    The marker reserves ``37 + len(str(total))`` characters of the cap, so a turn
    whose only non-whitespace sits in that band is stored as
    ``" " * keep + marker`` — its whole readable body IS the marker. ``_SENT``
    parses the marker as a sentence, so the v1 extractor minted a Point whose
    entire content was the module's own marker (reproduced in review). Both
    directions are pinned here: a marker-only turn contributes nothing, while a
    turn that HAS content still carries its marker to the model — which is the
    recorded #4897 fidelity decision and must not be traded away by this fix.

    ⛔ THE MIXED-CONVERSATION LEG BELOW IS WHAT BINDS THE ROUND-15 AND ROUND-16
    PREDICATES (#4897 review rounds 15 and 16, P1). The round-14 skip tested the
    marker-free body for BLANKNESS, which a clipped body of non-whitespace
    non-sentences passes. The single-turn fixtures above did not catch it because
    the entry gate refuses these turns alone; a MIXED conversation admits them, and
    it is the extractor transcript (not the gate's) that carries the markers.
    Measured end to end through the m2 extractor on this exact conversation, before
    the round-15 fix: 3 extracted points — the two extras being this module's own
    markers.

    ⛔ ROUND 16: TESTING THE MARKER-FREE BODY IS NECESSARY BUT NOT SUFFICIENT.
    The round-15 form still built the transcript line from the WHOLE content, and
    ``_SENT`` takes a run of NON-terminators plus AT MOST one terminator — so when
    the retained body ENDS with a sentence terminator the marker lands after it and
    becomes its OWN match, hence its own utterance, hence (``LLMExtractor.run``
    mints one Point per utterance 1:1) its own Point. That is the ``sentence_then_marker``
    fixture below: ``"a" * 4958 + "." + " " * 500``, whose 4959th character is
    ``keep = cap - len(marker)`` — a boundary any prose turn crosses constantly.
    ⛔ THE NUMBERS BELONG TO THE CONVERSATION THEY WERE MEASURED ON (round 17, P3):
    on the MIXED conversation below the round-15 form extracted 3 points where
    ``origin/main`` extracts 2, but on this SINGLE fixture the same defect measured 2
    against 1 — attributing the 3/2 to the fixture was itself a defect. The fix
    attaches the marker INSIDE the final sentence, immediately before that sentence's
    own terminator, so the two are ONE match; appending it after the terminator does
    not work.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_window,
        _session_llm_transcript,
    )
    # Strips the marker AND its length clause, so what remains is the text the
    # marker rode with. A point that is ONLY the marker reduces to nothing.
    # ``re`` is already imported at module scope — do not shadow it here (`ruff`
    # I001 flags a first-party import placed after the function's from-imports).
    _MARKER_STANDALONE_RE = re.compile(
        re.escape(_CAPTURE_TRUNCATION_SENTINEL) + r" original length \d+ chars\]")
    band = " " * (_CAPTURE_TURN_CAP - 40) + "REALCONTENT" + "x" * 1000
    windowed = _capture_turn_window([{"role": "user", "content": band}])
    assert _CAPTURE_TRUNCATION_SENTINEL in windowed[0]["content"], (
        "precondition: this turn is stored marker-only")
    transcript, _est = _session_llm_transcript(windowed)
    assert _CAPTURE_TRUNCATION_SENTINEL not in transcript, (
        f"a marker-only turn must not become a claim; got {transcript!r}")

    # The fidelity decision stands: a turn WITH content keeps its marker.
    real = _capture_turn_window([{"role": "user", "content": "hello " * 2000}])
    real_transcript, _est = _session_llm_transcript(real)
    assert _CAPTURE_TRUNCATION_SENTINEL in real_transcript, (
        "a turn that HAS content must still carry its marker to the model")

    # ⛔ A CLIPPED BODY OF NON-SENTENCES IS STILL NOTHING TO EXTRACT. Two
    # fixtures: single dots (marker-free body has no >=3-char sentence) and a lone
    # ``X`` followed by spaces. Both are non-whitespace, so the round-14 blank test
    # let them through — and the marker then became the sentence.
    mixed = [
        {"role": "user", "content": "I think the auth dead-end is the top issue."},
        {"role": "user", "content": "  .  " * 2000},
        {"role": "user", "content": "X" + " " * 6000},
        # Round 16: the boundary where the retained body ENDS with a terminator.
        # `keep` is `cap - len(marker)`, so this is "the character at the cut is a
        # '.'" — ordinary prose reaches it constantly, and it was the one input on
        # which the round-15 form regressed `origin/main` (3 points vs 2).
        {"role": "user", "content": "a" * 4958 + "." + " " * 500},
    ]
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    res = sdk._capture_session(mixed)
    assert res["ok"] is True, res["errors"]
    marked = [p for p in res["points"]
              if _CAPTURE_TRUNCATION_SENTINEL in (p.get("text") or "")]
    # A point may MENTION the marker (it rides inside the sentence it belongs to),
    # but no point may BE the marker: strip the sentinel and the length clause and
    # what remains must still be real text.
    bare = [p for p in marked
            if len(_MARKER_STANDALONE_RE.sub("", p["text"]).strip()) < 3]
    assert not bare, f"a marker-only turn minted a synthetic claim: {bare}"
    assert res["extracted"] >= 1, mixed  # the real turn still extracts

    # And the marker must not have been traded away to achieve that: the turn
    # whose body really does end at the cut still carries it.
    windowed = _capture_turn_window(
        [{"role": "user", "content": "a" * 4958 + "." + " " * 500}])
    transcript, _est = _session_llm_transcript(windowed)
    assert _CAPTURE_TRUNCATION_SENTINEL in transcript, (
        "the marker must still reach the model for a turn that has content")


def test_the_default_v2_lane_cannot_mint_a_claim_from_a_marker_only_turn():
    """#4897 round 18 P2: the sibling lane must not disagree with the transcript.

    The rounds 14-16 skip lives in ``_session_llm_transcript`` — the m2 lane and
    the Source summary. The DEFAULT lane is ``_extract_session_v2``, which hands
    the raw turns to ``extractor_v2._edus_from_conversation``, and that builder
    keeps any turn with truthy content: a clipped turn whose real body is a lone
    ``X`` was fed to the model as ``"X …[truncated: …]"``, i.e. a turn with
    nothing to say whose only sentence is this module's own marker. Pinned here
    as an EDU-LEVEL invariant (no DB, no provider, no LLM): the marker-only turn
    yields no edu, the real turn still does, and turn INDICES are unshifted.

    ⛔ NARROW BY CONSTRUCTION — an UNMARKED short turn (``"ok"``) is untouched,
    and a marked turn that still has a sentence keeps its marker. The fix must
    not silently become "drop every short turn from v2"; that would be a
    different, unreviewed change to the default extraction lane.
    """
    from tortoise.extractor_v2 import _edus_from_conversation
    from tortoise.sdk import (
        _blank_unextractable_marked_turns,
        _capture_truncation_marker,
    )

    marker = _capture_truncation_marker(6001)
    conversation = [
        {"role": "user", "content": "a real sentence here."},
        {"role": "assistant", "content": "X" + marker},
        {"role": "user", "content": "another real sentence."},
    ]
    blanked = _blank_unextractable_marked_turns(conversation)

    # Length preserved: the edu builder derives each turn's index from its
    # POSITION, and `_resolve_source_turn` anchors quotes to those indices.
    assert len(blanked) == len(conversation)
    assert blanked[0]["content"] == conversation[0]["content"]
    assert blanked[1]["content"] == "", "the marker-only turn is still content"
    assert blanked[2]["content"] == conversation[2]["content"]
    assert conversation[1]["content"] == "X" + marker, "input mutated in place"

    edus = _edus_from_conversation(blanked)
    assert [e["index"] for e in edus] == [0, 2], (
        f"the marker-only turn produced an edu, or indices shifted: {edus}")
    assert all(marker not in e["text"] for e in edus), (
        f"the marker reached the v2 model as its own turn: {edus}")

    # Narrowness — the two ways this fix could over-reach.
    short = _blank_unextractable_marked_turns([{"role": "user", "content": "ok"}])
    assert short[0]["content"] == "ok", "an unmarked short turn was dropped"
    kept = _blank_unextractable_marked_turns(
        [{"role": "user", "content": "a real sentence. " + marker}])
    assert kept[0]["content"].endswith(marker), (
        "a marked turn WITH content lost its marker")

    # Idempotent: a blanked turn carries no marker, so a second pass is a no-op.
    assert _blank_unextractable_marked_turns(blanked) == blanked


def test_extract_session_v2_blanks_a_marker_only_turn_before_the_pipeline(
        sdk, monkeypatch):
    """#4897 round 18 P2 — the WIRING, not just the helper.

    The helper test above would still pass if nobody called it. This drives the
    DEFAULT lane's real entry point and captures the conversation the v2
    pipeline actually receives, so deleting the call site reds this test.
    ``extract_session_v2`` is replaced (the same seam the session-date tests
    use), so no provider key, network or DB is involved; the autouse mock seam
    satisfies the lane's inner provider gate.
    """
    import tortoise.extractor_v2 as ev2
    from tortoise.sdk import _capture_truncation_marker

    marker = _capture_truncation_marker(6001)
    seen: list = []

    def _fake_extract(model, conversation, **kw):
        seen.append(conversation)
        return {"payload": None, "minted_kinds": [], "supersessions": [],
                "chain_notes": [], "link_before_create": [],
                "warnings": [], "story_arc": "", "search": {},
                "stats": {}, "errors": ["no payload produced"]}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    sdk._extract_session_v2(
        [{"role": "user", "content": "a real sentence here."},
         {"role": "assistant", "content": "   X" + marker}],
        session_id="s-marker-lane", now="2026-08-20T00:00:00Z")

    assert len(seen) == 1, "the v2 pipeline was not reached"
    received = seen[0]
    assert len(received) == 2, "the turn list was renumbered, not blanked"
    assert received[0]["content"] == "a real sentence here."
    assert received[1]["content"] == "", (
        f"a marker-only turn reached the v2 pipeline: {received[1]!r}")


def test_the_clippers_blank_set_is_explicit():
    """#4897 review round 15, P3: blankness is an explicit code-point set.

    ``_clip_capture_turn_content`` used ``not content.strip()`` while the shipped
    TS clipper used ``!content.trim()``, and the two disagree on exactly five code
    points — U+001C-U+001F and U+0085 (Python-stripped, JS-kept) and U+FEFF
    (JS-stripped, Python-kept). The Python clipper now uses
    ``_CAPTURE_BLANK_CHARS``, the union, so no input one side called blank becomes
    non-blank on the other. This pins the Python side natively (so a revert to
    ``.strip()`` reds even where Node is absent); the TS half is pinned to the
    same set by the cross-language parity case in ``tests/test_pi_capture_hooks.py``.
    """
    from tortoise.sdk import (
        _CAPTURE_BLANK_CHARS,
        _CAPTURE_NONBLANK_RE,
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _clip_capture_turn_content,
    )
    # Both directions of the divergence `str.strip()` got wrong.
    for cp in ("\u001c", "\u001d", "\u001e", "\u001f", "\u0085", "\ufeff"):
        assert cp in _CAPTURE_BLANK_CHARS, hex(ord(cp))
        assert not _CAPTURE_NONBLANK_RE.search(cp * 10), hex(ord(cp))
        out = _clip_capture_turn_content(cp * (_CAPTURE_TURN_CAP + 1))
        assert _CAPTURE_TRUNCATION_SENTINEL not in out, (
            f"a blank retention must not be marked: {out[-60:]!r}")
    # And a NON-blank whitespace-lookalike is still marked.
    assert _CAPTURE_NONBLANK_RE.search("\u200b" * 10)
    out = _clip_capture_turn_content("\u200b" * (_CAPTURE_TURN_CAP + 1))
    assert _CAPTURE_TRUNCATION_SENTINEL in out


def test_capture_writes_mitigates_artifact(sdk, monkeypatch):
    """#1532 D3: capture applies v2 payload MITIGATES -> mitigation artifact
    identical to the commit path (mitigation Point + IMPL + mitigated_by),
    with the same content-derived reason."""
    import tortoise.extractor_v2 as ev2
    payload = {"session_id": "sess_mit", "story_arc": "", "entities": [],
               "events": [],
               "points": [
                   {"id": "pt_x", "content": "it's cheap",
                    "pointKind": "statement"},
                   {"id": "pt_a", "content": "option A",
                    "pointKind": "statement"},
                   {"id": "pt_z", "content": "we can raise the price",
                    "pointKind": "statement"},
               ],
               "operators": [
                   {"src": "pt_x", "dst": "pt_a", "op_type": "IMPL",
                    "direction": "unidirectional"},
                   {"src": "pt_z", "dst": "pt_a", "op_type": "MITIGATES",
                    "target": {"src": "pt_x", "dst": "pt_a",
                               "op_type": "IMPL"},
                    "strength": 0.4},
               ],
               "supersessions": [], "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    res = sdk._capture_session(
        [{"role": "user", "content": "we can raise the price."}])
    assert res["ok"] is True, res["errors"]
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (op:Point {is_operator:true, op_type:'IMPL'}) "
        "MATCH (m:Point)-[:IMPL]->(op) "
        "MATCH (op)-[:mitigated_by]->(m) "
        "RETURN m.mitigation_strength, m.content",
    ).result_set
    assert rows, "capture must write the mitigation artifact"
    assert rows[0][0] == 0.4
    assert "raise the price" in rows[0][1], \
        f"reason must be the mitigating point's content, got {rows[0][1]!r}"
    # #4937 INVARIANT GUARD (the regression pin for the refusal itself is
    # tests/test_sdk.py::test_mitigates_is_not_an_operator_kind): the payload
    # spelling is a BRIDGE-ATTACK record — it attaches to the IMPL operator
    # above and must NOT create a peer operator kind. This holds on main too,
    # so it guards the invariant rather than the #4937 diff.
    peer = proj.g.query(
        "MATCH (o:Point {is_operator:true}) WHERE o.op_type = 'MITIGATES' "
        "RETURN count(o)").result_set
    assert peer[0][0] == 0, \
        "MITIGATES must not materialize as a generic operator kind (#4937)"


def test_capture_mitigates_deep_miss_dropped_not_raised(sdk, monkeypatch):
    """#1532 D3: a MITIGATES whose target IMPL edge is absent is DROPPED
    (support-edge-first, DE2E-11 negative) — never raises, never attaches."""
    import tortoise.extractor_v2 as ev2
    payload = {"session_id": "sess_mitmiss", "story_arc": "", "entities": [],
               "events": [],
               "points": [
                   {"id": "pt_x", "content": "it's cheap",
                    "pointKind": "statement"},
                   {"id": "pt_z", "content": "we can raise the price",
                    "pointKind": "statement"},
               ],
               "operators": [
                   {"src": "pt_z", "dst": "pt_a", "op_type": "MITIGATES",
                    "target": {"src": "pt_x", "dst": "pt_a",
                               "op_type": "IMPL"},
                    "strength": 0.4},
               ],
               "supersessions": [], "client_commit_id": "ccid"}
    monkeypatch.setattr(ev2, "extract_session_v2",
                        lambda *a, **kw: _v2_out(payload=payload))
    res = sdk._capture_session(
        [{"role": "user", "content": "we can raise the price."}])
    assert res["ok"] is True, \
        "a deep-miss mitigation must never fail the capture"
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (m:Point)-[:mitigated_by]->(op:Point) RETURN count(m)",
    ).result_set
    assert rows[0][0] == 0, \
        "no mitigation may attach without its target IMPL edge"


def test_client_commit_id_capture_parity(sdk, monkeypatch):
    """#1532 MECE: capture routes through the SAME supersessions-inclusive
    computation as commit — assertion, not re-implementation (E5 #1537 owns
    the functional 3-site agreement; the capture payload is execute_embed's,
    stamped at site 1 and re-stamped identically at _post_commit site 2)."""
    from tortoise import extractor_v2 as ev2
    from tortoise.commit_schema import compute_client_commit_id
    captured: dict = {}
    real = ev2.extract_session_v2

    def spy(model, conversation, **kw):
        out = real(model, conversation, **kw)
        if out.get("payload"):
            captured["payload"] = out["payload"]
        return out

    monkeypatch.setattr(ev2, "extract_session_v2", spy)
    res = sdk._capture_session([{"role": "user",
                                "content": "we adopted strategy B, dropping A."}])
    assert res["ok"] is True, res["errors"]
    payload = captured.get("payload")
    assert payload, "capture must produce a Layer-1 payload (v2 wiring)"
    cid = payload["client_commit_id"]
    assert cid, "payload must carry a stamped client_commit_id"
    expected = compute_client_commit_id(
        payload["session_id"], payload["points"], payload["entities"],
        payload["operators"], payload["summary"], payload["story_arc"],
        payload.get("events", []), payload.get("supersessions", []))
    assert cid == expected, \
        "capture payload id must equal the shared supersessions-inclusive computation"
    # Re-stamping through the commit path's _post_commit signature (site 2)
    # reproduces the same id — capture and commit cannot drift.
    assert compute_client_commit_id(
        payload["session_id"], payload["points"], payload["entities"],
        payload["operators"], payload["summary"], payload["story_arc"],
        payload.get("events", []), payload.get("supersessions", [])) == cid


# ═══════════════════════════════════════════════════════════════════════════
# #1727 Slice 2 (Task 11) — server-enforced consent + Session.harness +
# idempotency + per-harness receipts (hosted POST /v1/sessions).
#
# The SDK-level tests above exercise capture_session directly (no consent
# gate — the gate is hosted-only). These tests drive the HOSTED endpoint with
# a TestClient against a temp embedded DB (the test_hosted_api pattern: SDK
# init patched so registry + team graphs share one temp DB).
# ═══════════════════════════════════════════════════════════════════════════


_CONSENT_TEAM = {
    "org_id": "team-1727-consent", "tier": "free", "key_id": "k-1727",
    # C5 #2114: C2 owner class (legacy tt_ key) — scope-less key_id dicts
    # 403 the capture gates otherwise.
    "legacy_full_access": True, "max_points": 100000,
    # #4010: the resolved-limits contract carries EVERY resource — sessions is
    # unlimited (explicit None), and a MISSING key is fail-closed.
    "max_sessions": None,
}


def _provision_team(org_id: str) -> None:
    """Create the registry Team node (onboarding state lives on it)."""
    _ha._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": org_id, "st": "{}"},
    )


@pytest.fixture()
def consent_client(tmp_path, monkeypatch):
    """Hosted TestClient for the session-recording/harness/receipt surface.

    The team starts DEFAULT-ON (session_recording defaults to True via the
    read-time merge — #1927, no consent gate; the fixture does not seed the
    flag). Tests that need the off-switch seed session_recording=False via
    _update_onboarding_state. The Team node is PROVISIONED first — the
    registry state writer is a MATCH...SET (silent no-op without the node),
    mirroring the production provision path.
    TORTOISE_SESSION_LLM_MOCK=1 satisfies the provider gate.
    """
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    # #2127 wave 2: shared helper — patch __init__ → temp DB, #1950
    # TORTOISE_DB_PATH pin, close-then-clear at enter; pop-env → restore
    # __init__ → deterministic anchor close → clear overrides at exit.
    # Supersedes the local _patch_sdk_to_temp/_close_keepalive_anchors pair
    # (this fixture was already #1950-canonical — pin + close present; the
    # helper is the single source of truth now).
    with patched_tortoise_sdk(str(tmp_path / "c.db")):
        app.dependency_overrides[get_current_org] = lambda: dict(_CONSENT_TEAM)
        _provision_team(_CONSENT_TEAM["org_id"])
        with verdict_client(app) as tc:
            yield tc


def _opt_in(org_id: str = _CONSENT_TEAM["org_id"], enabled: bool = True):
    _ha._update_onboarding_state(org_id, session_recording=enabled)
    # #1950: self-verify — read back through the same registry path the
    # consent gate uses. A silently-no-op seed would surface as a confusing
    # 403 downstream; fail loud HERE with the actual persisted state.
    readback = _ha._get_onboarding_state(org_id)
    assert readback.get("session_recording") is enabled, (
        f"consent seed not visible to gate read (team={org_id}): {readback}"
    )
    return readback


def _state(org_id: str = _CONSENT_TEAM["org_id"]) -> dict:
    return _ha._get_onboarding_state(org_id)


def _graph(org_id: str = _CONSENT_TEAM["org_id"]):
    return _ha._make_sdk(namespace=org_id)._get_proj()


def _session_count(org_id: str = _CONSENT_TEAM["org_id"]) -> int:
    rows = _graph(org_id).g.query(
        "MATCH (s:Session) RETURN count(s)").result_set
    return int(rows[0][0])


_CONV = [{"role": "user", "content": "we decided to ship the memory capture slice"},
         {"role": "assistant", "content": "agree — the consent gate is the P0"},
         {"role": "user", "content": "ok"}]

_CONV_B = [{"role": "user", "content": "we should open the mobile beta to external testers"},
           {"role": "assistant", "content": "agreed — crash-free sessions are the gate"},
           {"role": "user", "content": "ok"}]


def test_fresh_team_captures_by_default(consent_client):
    """#1927: session_recording defaults to TRUE — a fresh team (never
    toggled) POSTs a session with NO gate and gets a 200 + Session write.
    The read-time default merge provides the flag; no opt-in required."""
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude"})
    assert r.status_code == 200, r.text
    assert _session_count() == 1, "default-on team must capture"


def test_hosted_capture_anchors_its_extractedfrom_links(consent_client):
    """#8501 — the hosted lane records the version each captured Point was read
    from, exactly as the SDK lane does (#1727/#4014 byte-parity).

    FAILS BEFORE: the session `:Source` was still the empty-hash stub while
    extraction created the Points, so every `extractedFrom` link carried a NULL
    `sourceVersion` (the hosted half of the same ordering defect) — and a
    revised transcript could never mark those Points stale.
    """
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude"})
    assert r.status_code == 200, r.text

    rows = _graph().g.query(
        "MATCH (p:Point)-[r:extractedFrom]->(s:Source) "
        "RETURN p.id, r.sourceVersion, s.contentHash").result_set
    assert rows, "the hosted capture produced no extractedFrom link — guard"
    unanchored = [row for row in rows if not row[1]]
    assert not unanchored, (
        f"hosted capture left Points unanchored (#8501): {unanchored!r}")
    for pid, recorded, current in rows:
        assert current and recorded == current, (
            f"hosted {pid} recorded {recorded!r}, read from {current!r}")


def test_off_switch_stops_capture_409(consent_client):
    """#1927: the off-switch (session_recording=False) STOPS ingestion with
    a clear 409 (NOT the old 403 consent error) — no Session write, no
    receipt, per-harness last-error recorded so the dashboard row shows why."""
    _opt_in(enabled=False)
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude"})
    assert r.status_code == 409, r.text
    assert "disabled" in _detail_text(r)
    assert _session_count() == 0, "off-switch must not write a Session"
    st = _state()
    assert st.get("session_capture_last_error_claude"), \
        "409 must record the per-harness last error"
    assert st.get("session_capture_receipt_claude") is None, \
        "409 must not record a receipt"


def test_opted_200_and_harness_persisted(consent_client):
    """Task 11: opted team → 200; Session.harness persisted graph-side."""
    _opt_in()
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "codex"})
    assert r.status_code == 200, r.text
    rows = _graph().g.query(
        "MATCH (s:Session) RETURN s.id, s.harness").result_set
    assert len(rows) == 1
    assert rows[0][1] == "codex", f"harness not persisted: {rows}"


def test_harness_none_never_erases_stored_value(consent_client):
    """Task 11 (set-only-when-present): a re-POST without harness must NEVER
    erase a stored harness value."""
    _opt_in()
    r1 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV, "harness": "pi",
                                   "session_id": "s-harness-keep"})
    assert r1.status_code == 200, r1.text
    r2 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV,
                                   "session_id": "s-harness-keep"})
    assert r2.status_code == 200, r2.text
    rows = _graph().g.query(
        "MATCH (s:Session {id:'s-harness-keep'}) RETURN s.harness").result_set
    assert rows[0][0] == "pi", f"harness erased by harness-less re-POST: {rows}"


def test_invalid_harness_422_opted_team(consent_client):
    """Task 11 (P2): invalid harness on an OPTED team → 422, no write. The
    invalid value must be visible (never a silent drop or a 200)."""
    _opt_in()
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "vim"})
    assert r.status_code == 422, r.text
    assert "harness" in json.dumps(r.json()["detail"]).lower()
    assert _session_count() == 0, "invalid harness must not write"


def test_repost_same_session_id_zero_new(consent_client):
    """Task 11 (T2-P2c): re-POST of the same session_id mints ZERO new
    nodes for Session + turn Points, and extraction is skipped (mode
    'replayed') — the M2/v2 extracted points are not deterministically keyed,
    so they are not in scope."""
    _opt_in()
    payload = {"conversation": _CONV, "session_id": "s-idem-1727",
               "harness": "claude"}
    r1 = consent_client.post("/v1/sessions", json=payload)
    assert r1.status_code == 200, r1.text
    g = _graph()
    s1 = _session_count()
    t1 = g.g.query("MATCH (t:Point {pointKind:'event'}) RETURN count(t)"
                   ).result_set[0][0]
    ev1 = g.g.query("MATCH (e:Event {eventKind:'sessionCaptured'}) "
                    "RETURN count(e)").result_set[0][0]
    r2 = consent_client.post("/v1/sessions", json=payload)
    assert r2.status_code == 200, r2.text
    assert r2.json()["extraction_mode"] == "replayed", r2.json()
    assert r2.json()["extracted"] == 0, r2.json()
    assert _session_count() == s1, "Session count changed on re-POST"
    t2 = g.g.query("MATCH (t:Point {pointKind:'event'}) RETURN count(t)"
                   ).result_set[0][0]
    assert t2 == t1, f"turn Points grew on re-POST: {t1} -> {t2}"
    ev2 = g.g.query("MATCH (e:Event {eventKind:'sessionCaptured'}) "
                    "RETURN count(e)").result_set[0][0]
    assert ev2 == ev1, f"sessionCaptured Events grew on re-POST: {ev1} -> {ev2}"
    # Exactly one Session node — convergence (T1-P3).
    assert _session_count() == 1


def test_receipt_requires_durable_data(consent_client):
    """Task 11 (T1-P12): the receipt is set ONLY on a 2xx — the data is
    durable at that point. A receipt-PATCH failure must never report a
    receipt; the retry with the same session_id converges to ONE Session."""
    _opt_in()
    calls = {"receipt_writes": 0}

    real_update = _ha._update_onboarding_state

    def failing_update(org_id, **fields):
        if any(k.startswith("session_capture_receipt") for k in fields):
            calls["receipt_writes"] += 1
            raise RuntimeError("simulated receipt PATCH failure")
        return real_update(org_id, **fields)

    import tortoise.hosted_api as ha_mod
    ha_mod._update_onboarding_state = failing_update
    try:
        r1 = consent_client.post("/v1/sessions",
                                 json={"conversation": _CONV,
                                       "session_id": "s-receipt-1727"})
        # The capture itself 200s (the mutation happened); the receipt write
        # failed — the response still carries the session.
        assert r1.status_code == 200, r1.text
        assert calls["receipt_writes"] == 1
    finally:
        ha_mod._update_onboarding_state = real_update
    # Retry with the same session_id → converges to exactly one Session.
    r2 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV,
                                   "session_id": "s-receipt-1727"})
    assert r2.status_code == 200, r2.text
    assert _session_count() == 1, "receipt-failure retry must converge"
    assert _state().get("session_capture_receipt_claude") is None
    assert _state().get("session_capture_receipt") is not None, \
        "bare receipt written on the converged 2xx (harness-less retry)"


def test_receipt_2xx_only_and_last_error_lifecycle(consent_client):
    """Task 11 (T1-P12 + cycle-4 P1-2): receipt set ONLY on 2xx; per-harness
    last-error set on non-2xx and CLEARED on 2xx.

    #4188: the non-2xx trigger is the empty-conversation 422 — the old
    no-provider trigger is now a 2xx (the capture is STORED and only
    extraction is skipped)."""
    _opt_in()
    # non-2xx: empty conversation → 422 → last_error set, no receipt
    r = consent_client.post("/v1/sessions",
                            json={"conversation": [], "harness": "claude"})
    assert r.status_code == 422, r.text
    st = _state()
    assert st.get("session_capture_last_error_claude"), \
        "non-2xx must set session_capture_last_error_claude"
    assert st.get("session_capture_receipt_claude") is None, \
        "no receipt on a non-2xx"
    # 2xx: a real conversation → receipt set, last_error cleared
    r2 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV, "harness": "claude"})
    assert r2.status_code == 200, r2.text
    st2 = _state()
    assert st2.get("session_capture_receipt_claude"), \
        "2xx must set the per-harness receipt"
    assert st2.get("session_capture_last_error_claude") is None, \
        "2xx must clear the per-harness last error"


def test_off_switch_keeps_existing_sessions(consent_client):
    """#1927: after the off-switch (session_recording=False), POST → 409
    while EXISTING Sessions stay untouched — and the blocked POST uses a
    FRESH session_id so an errant write would surface (count grows)."""
    _opt_in()
    r1 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV,
                                   "session_id": "s-decline-1727"})
    assert r1.status_code == 200, r1.text
    assert _session_count() == 1
    # off-switch (toggle-off writes the same key)
    _opt_in(enabled=False)
    r2 = consent_client.post("/v1/sessions",
                             json={"conversation": _CONV,
                                   "session_id": "s-off-1927-fresh"})
    assert r2.status_code == 409, r2.text
    assert "disabled" in _detail_text(r2)
    # existing Sessions untouched AND no new node from the blocked POST
    assert _session_count() == 1, \
        "off-switch must never remove already-captured sessions nor write"


def test_off_switch_409_first_before_provider_gate(
        consent_client, no_provider_keys):
    """#1927 (review P2): the 409 opt-out check is FIRST in the gate stack —
    a disabled team with NO provider key gets 409, never the stored keyless
    capture path. ``no_provider_keys`` (#3695) is the whole gate key set, so
    the 409 cannot be satisfied by an ambient provider key."""
    _opt_in(enabled=False)
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude"})
    assert r.status_code == 409, r.text
    assert "disabled" in _detail_text(r)


def test_off_switch_409_first_before_quota_gate(consent_client):
    """#1927 (review P2): a disabled team OVER quota gets 409, not the
    quota 402 — the opt-out check precedes the points-estimate gate."""
    _opt_in(enabled=False)
    # push the estimate astronomically high so any quota gate would 402
    orig = _ha._session_extraction_estimate
    _ha._session_extraction_estimate = lambda w: 10**9
    try:
        r = consent_client.post("/v1/sessions",
                                json={"conversation": _CONV, "harness": "claude"})
    finally:
        _ha._session_extraction_estimate = orig
    assert r.status_code == 409, r.text
    assert "disabled" in _detail_text(r)


def test_legacy_true_team_captures_200(consent_client):
    """#1927: a team with session_recording=True (the previous consent flag
    — now the default) captures fine; the flag still reads as the off-switch."""
    _opt_in(enabled=True)  # same flag a legacy team would carry
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV})
    assert r.status_code == 200, r.text
    assert _session_count() == 1


# ═══════════════════════════════════════════════════════════════════════════
# #1727 Slice 2 (Task 12) — session → entity linking (aboutObject).
# ═══════════════════════════════════════════════════════════════════════════

def _object(proj, oid: str, name: str):
    proj.apply({"type": "ObjectRegistered", "id": oid, "name": name,
                "object_kind": "pm:issue", "title": name})


def _link_edges(proj, label: str, sid: str) -> set:
    rows = proj.g.query(
        f"MATCH (s:{label} {{id:$sid}})-[:aboutObject]->(o:Object) "
        "RETURN o.id", params={"sid": sid}).result_set
    return {r[0] for r in rows}


def test_session_links_full_url_form(consent_client):
    """Task 12: github.com/{org}/{repo}/issues/{n} in the conversation links
    the Session + the matching turn Point via aboutObject; counters tracked."""
    from tortoise.session_link import extract_refs
    _opt_in()
    proj = _graph()
    _object(proj, "github-issue-test/repo-42", "test/repo#42")
    conv = [{"role": "user",
             "content": "we should fix github.com/test/repo/issues/42 first"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-url"})
    assert r.status_code == 200, r.text
    # Session: all-matches (1 target). The turn Point that mentioned it
    # carries the first-match link.
    assert _link_edges(proj, "Session", "s-link-url") == {"github-issue-test/repo-42"}
    rows = proj.g.query(
        "MATCH (s:Session {id:'s-link-url'}) "
        "RETURN s.entity_links_attempted, s.entity_links_created").result_set
    assert rows[0][0] >= 1, f"attempted not tracked: {rows}"
    assert rows[0][1] >= 1, f"created not tracked: {rows}"
    # The trigger regex itself is pinned (unit-level).
    refs = extract_refs("see github.com/acme/web/issues/7 now")
    assert refs == [{"org": "acme", "repo": "web", "num": "7", "form": "url"}]


def test_session_links_repo_num_and_bare_num_forms(consent_client):
    """Task 12: {repo}#{n} (name-suffix) and bare #n (guarded) forms link;
    the bare-#n false-positive guard rejects C#42 / v#42 / dir/42."""
    from tortoise.session_link import extract_refs
    _opt_in()
    proj = _graph()
    _object(proj, "github-issue-acme/tortoise-12", "acme/tortoise#12")
    _object(proj, "github-issue-acme/other-7", "acme/other#7")
    conv = [{"role": "assistant",
             "content": "tortoise#12 is the blocker; other#7 too"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-repo"})
    assert r.status_code == 200, r.text
    assert _link_edges(proj, "Session", "s-link-repo") == {
        "github-issue-acme/tortoise-12", "github-issue-acme/other-7"}
    # Guard: the bare-#n false-positive guard rejects #n preceded by alnum
    # or slash — `docs/#42` never matches, and inside `C#42` the bare form
    # does NOT fire (only the {repo}#{n} form, which is legitimately
    # ambiguous for single-letter repos — resolution still no-ops without a
    # matching Object).
    assert extract_refs("docs/#42") == []
    assert all(r["form"] != "bare_num" for r in extract_refs("C#42"))
    assert extract_refs("C#42 is a language") == [
        {"repo": "C", "num": "42", "form": "repo_num"}]
    # Guarded bare #n (whitespace/start-of-line preceded) matches.
    refs = extract_refs("fix #42 now")
    assert any(r["form"] == "bare_num" and r["num"] == "42" for r in refs)


def test_session_links_cross_org_ambiguous_no_link(consent_client):
    """Review PR #1827: an org-ambiguous ref (#n / {repo}#{n}) links ONLY
    when EXACTLY ONE Object matches — the same bare #42 or tortoise#12 can
    exist in every org, so multiple matches are an honest no-match (never a
    fabricated aboutObject edge)."""
    _opt_in()
    proj = _graph()
    _object(proj, "github-issue-acme/tortoise-12", "acme/tortoise#12")
    _object(proj, "github-issue-other/tortoise-12", "other/tortoise#12")
    conv = [{"role": "user",
             "content": "tortoise#12 is in two orgs — see also #12"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-ambig"})
    assert r.status_code == 200, r.text
    assert _link_edges(proj, "Session", "s-link-ambig") == set(), \
        "ambiguous suffix must not fabricate aboutObject edges"


def test_session_links_first_match_per_point_all_for_session(consent_client):
    """Task 12: the SESSION links all matches; each turn POINT links only its
    FIRST match (pinned trigger rule)."""
    _opt_in()
    proj = _graph()
    _object(proj, "github-issue-test/repo-1", "test/repo#1")
    _object(proj, "github-issue-test/repo-2", "test/repo#2")
    conv = [{"role": "user",
             "content": "test/repo#1 and test/repo#2 are both in flight"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-first"})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert _link_edges(proj, "Session", sid) == {
        "github-issue-test/repo-1", "github-issue-test/repo-2"}
    # The single turn point links only the FIRST ref (#1).
    turn_edges = _link_edges(proj, "Point", f"{sid}_t0")
    assert turn_edges == {"github-issue-test/repo-1"}, turn_edges


def test_session_links_no_match_honest(consent_client):
    """Task 12: no references in the conversation ⇒ no links, no counters,
    no error — honest no-match (nothing fabricated)."""
    _opt_in()
    proj = _graph()
    conv = [{"role": "user", "content": "plain chit-chat with no refs"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-none"})
    assert r.status_code == 200, r.text
    assert _link_edges(proj, "Session", "s-link-none") == set()
    rows = proj.g.query(
        "MATCH (s:Session {id:'s-link-none'}) "
        "RETURN s.entity_links_attempted, s.entity_links_created").result_set
    assert rows[0][0] is None and rows[0][1] is None, \
        f"counters must stay unset on no-match: {rows}"


def test_session_links_resolve_after_index(consent_client):
    """Task 12 (T1-P15): a session captured BEFORE the entity existed carries
    no link; the index-completion re-link pass resolves it (resolve-to-current
    by stable Object id)."""
    _opt_in()
    proj = _graph()
    conv = [{"role": "user",
             "content": "ship github.com/test/repo/issues/99 this week"}]
    r = consent_client.post("/v1/sessions",
                            json={"conversation": conv, "harness": "claude",
                                  "session_id": "s-link-late"})
    assert r.status_code == 200, r.text
    assert _link_edges(proj, "Session", "s-link-late") == set(), \
        "no entity yet — honest no-match at capture time"
    # Index lands → entity materializes → re-link resolves.
    _object(proj, "github-issue-test/repo-99", "test/repo#99")
    _ha._relink_sessions_after_index(_CONSENT_TEAM["org_id"])
    assert _link_edges(proj, "Session", "s-link-late") == \
        {"github-issue-test/repo-99"}, "re-link on index completion must resolve"
    rows = proj.g.query(
        "MATCH (s:Session {id:'s-link-late'}) "
        "RETURN s.entity_links_attempted, s.entity_links_created").result_set
    assert rows[0][1] >= 1, f"counters updated after re-link: {rows}"


# ═══════════════════════════════════════════════════════════════════════════
# #1727 Slice 2 (Task 13) — tortoise_session_capture MCP tool.
# ═══════════════════════════════════════════════════════════════════════════

def _mcp_team_context(tmp_path, monkeypatch, *, org_id="team-1727-mcp",
                       seed_recording: bool = True):
    """Set the MCP auth ContextVars (hosted-tenant shape) + provision the
    team, so the tool's hosted pipeline runs against the temp DB.
    ``seed_recording`` controls whether the session_recording flag is
    explicitly seeded (True = the default for the consent-era tests; False =
    provision-only so the test exercises the read-time default-ON merge —
    #1927)."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        from tortoise.mcp_auth import _current_org_id, _current_org_limits, _transport_mode
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        # #2127 wave 2: shared helper — the old enter/exit plain-clear (no
        # pin, no anchor close) is the #1950 clear-without-close gap this
        # wave fixes; the helper adds the pin + close-then-clear at enter and
        # the deterministic close at exit. The MCP ContextVar set/reset stays
        # fixture-owned INSIDE the helper (they are per-call tokens, not SDK
        # state).
        with patched_tortoise_sdk(str(tmp_path / "mcp.db")):
            _provision_team(org_id)
            if seed_recording:
                _ha._update_onboarding_state(org_id, session_recording=True)
            tok_t = _current_org_id.set(org_id)
            tok_l = _current_org_limits.set(
                {"org_id": org_id, "tier": "free", "max_points": 100000,
                 "max_sessions": None})
            tok_m = _transport_mode.set("http")
            try:
                yield org_id
            finally:
                _current_org_id.reset(tok_t)
                _current_org_limits.reset(tok_l)
                _transport_mode.reset(tok_m)

    return _ctx()


def test_session_capture_tool_registered_and_invokeable(tmp_path, monkeypatch):
    """Task 13: the tool is registered in the registry AND invokeable with
    TORTOISE_SESSION_LLM_MOCK=1 — a real capture through the MCP surface
    (Session + receipt)."""
    from tortoise.mcp_server import tortoise_session_capture
    with _mcp_team_context(tmp_path, monkeypatch):
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-mcp-1727")
        st = _ha._get_onboarding_state("team-1727-mcp")
    assert result.get("session_id") == "s-mcp-1727", result
    # W5 (#2104): the memory_write_v1 envelope ALWAYS carries an error key
    # (None on success) — assert the null value, not key absence.
    assert not result.get("error"), result
    assert result.get("turns") == len(_CONV)
    assert st.get("session_capture_receipt_claude"), \
        "MCP capture must set the per-harness receipt"


def test_session_capture_tool_refuses_without_client_consent(tmp_path, monkeypatch):
    """#8547: the caller supplies ``conversation=`` and the tool runs
    server-side, so an absent client-carried consent assertion is DECLINED —
    a prompt-injected/confused agent cannot file arbitrary content without the
    host's explicit config consent."""
    from tortoise.capture_consent import use_request_capture_consent
    from tortoise.mcp_server import tortoise_session_capture
    with _mcp_team_context(tmp_path, monkeypatch):
        with use_request_capture_consent(False):
            result = tortoise_session_capture(
                conversation=_CONV, harness="claude",
                session_id="s-mcp-no-consent")
        st = _ha._get_onboarding_state("team-1727-mcp")
    assert result.get("code") == "capture_consent_required", result
    assert result.get("status") == 403, result
    assert "capture declined" in str(result.get("error", "")).lower(), result
    assert not st.get("session_capture_receipt_claude"), \
        "an unconsented MCP capture must not set a receipt"


def test_session_capture_tool_fresh_team_captures(tmp_path, monkeypatch):
    """#1927: a fresh (default-on, provision-only — NO explicit flag seed) team
    captures through the MCP surface (Session + receipt), proving the read-time
    recording-default merge. The #8547 client consent assertion is supplied by
    the suite-wide `_mcp_capture_consent_default_on` fixture (its refusal is
    pinned by `test_session_capture_tool_refuses_without_client_consent`)."""
    from tortoise.mcp_server import tortoise_session_capture
    with _mcp_team_context(tmp_path, monkeypatch, seed_recording=False):
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-mcp-1927-default")
        st = _ha._get_onboarding_state("team-1727-mcp")
    assert st.get("session_recording") is True, "read-time default must be ON"
    assert result.get("session_id") == "s-mcp-1927-default", result
    # W5 (#2104): memory_write_v1 envelope always carries error (None on
    # success) — assert the null value, not key absence.
    assert not result.get("error"), result
    assert result.get("turns") == len(_CONV)
    assert st.get("session_capture_receipt_claude"), \
        "MCP capture must set the per-harness receipt"


def test_session_capture_tool_off_switch_409(tmp_path, monkeypatch):
    """Task 13 + #1927: the MCP tool carries the SAME off-switch as the REST
    path — a team with recording disabled gets the clear 409-style error
    (stops ingestion), never a silent capture or the old 403."""
    from tortoise.mcp_auth import _current_org_id, _current_org_limits
    from tortoise.mcp_server import tortoise_session_capture
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    # #2127 wave 2: shared helper (same pin + deterministic-close upgrade
    # as _mcp_team_context — the old inline restore was plain-clear).
    with patched_tortoise_sdk(str(tmp_path / "mcp-opt.db")):
        _provision_team("team-1727-mcp-opt")
        _ha._update_onboarding_state("team-1727-mcp-opt",
                                     session_recording=False)
        tok_t = _current_org_id.set("team-1727-mcp-opt")
        tok_l = _current_org_limits.set(
            {"org_id": "team-1727-mcp-opt", "tier": "free",
             "max_points": 100000, "max_sessions": None})
        try:
            result = tortoise_session_capture(conversation=_CONV, harness="pi")
            st = _ha._get_onboarding_state("team-1727-mcp-opt")
        finally:
            _current_org_id.reset(tok_t)
            _current_org_limits.reset(tok_l)
    assert result.get("status") == 409, result
    assert "disabled" in result.get("error", ""), result
    assert st.get("session_capture_last_error_pi"), \
        "off-switch MCP attempt must record the per-harness last error"
    assert st.get("session_capture_receipt_pi") is None


def test_mcp_failed_recapture_names_the_stored_harness(tmp_path, monkeypatch):
    """#4898: the MCP capture's failure path must attribute
    ``session_capture_last_error_<harness>`` to the SESSION's stored harness,
    never to the tool's raw ``harness`` argument — the same stored-or-claimed
    resolution (``_observed_capture_harness``) the REST capture applies to both
    per-harness keys (#3681 / #3700).

    The forged replay below is the #3681 shape, one key down: a ``claude``
    session re-captured with ``harness='cursor'`` and a FAILING payload. Before
    the fix the error is written under the CALLER's declaration
    (``session_capture_last_error_cursor``), so the dashboard paints the
    failure on the cursor row — a harness the server's own Session record
    contradicts.

    RED mutation: restore ``_record_capture_last_error(org_id, harness, ...)``
    (the raw tool argument) → the key becomes ``..._cursor`` → the stored-
    harness assertion fails. GREEN: the key names the stored ``claude`` and no
    cursor key is written.
    """
    from tortoise.mcp_server import tortoise_session_capture
    with _mcp_team_context(tmp_path, monkeypatch):
        # 1) a successful capture stamps the Session's stored harness = claude
        first = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-4898")
        assert not first.get("error"), first
        # 2) forged replay: SAME session_id, a DIFFERENT caller harness, and a
        # payload that FAILS at the empty-transcript 422 gate (the error path)
        failed = tortoise_session_capture(
            conversation=[], harness="cursor", session_id="s-4898")
        st = _ha._get_onboarding_state("team-1727-mcp")
    assert failed.get("status") == 422, failed
    # the registered key set is always present (None-valued when unset), so
    # read the SET keys — exactly one: the Session's stored harness.
    error_keys = {k for k, v in st.items()
                  if k.startswith("session_capture_last_error_") and v}
    assert error_keys == {"session_capture_last_error_claude"}, (
        f"a forged caller harness named the last-error key: {sorted(error_keys)}")
    assert st.get("session_capture_last_error_cursor") is None, (
        "the caller's declared harness claimed the last-error key")


def test_mcp_capture_renders_a_typed_detail_as_its_message(tmp_path, monkeypatch):
    """#12992: a TYPED `detail` must reach the dashboard sub-line as its MESSAGE.

    TWO consumers render one detail: this tool surface and
    `hosted_api._record_capture_last_error`, which stringifies a dict to
    `detail["message"]` precisely because "a Python repr would leak structure".
    The helper's branch only runs on a NON-string detail, so the tool passing
    `str(detail)` defeated it and the org-visible sub-line carried
    `{'code': 'quota_exceeded', …}` while the same refusal through REST — which
    passes `e.detail` untouched — painted the sentence.

    ⚠️ THE FIXTURE BELOW IS A **PLAIN** DICT, and that is the shape this test
    witnesses (#12992 review P2): the plain-dict refusals are the 403 scope /
    graph-scoped-team details and the 503's `{error_code, message}`. The
    points/cost 402's own production detail is NOT a plain dict —
    `quota_refusal_payload` returns a `quota.RefusalPayload`, a `dict` SUBCLASS
    whose `__str__` returns `message` (#4614) — so it already rendered readably
    under `str(detail)` and is the counter-example to this defect, not an
    instance of it. Raising the status as 402 here is incidental: what makes
    the mutation visible is the detail being a plain dict.

    RED mutation: restore `str(detail)` at the `_record_capture_last_error`
    call in `tortoise_session_capture` → the stored value becomes the repr and
    both assertions fail. GREEN: message on both surfaces, identically.
    """
    from tortoise.mcp_server import tortoise_session_capture

    typed = {"code": "quota_exceeded",
             "message": "Team points limit reached: 5 in use + 2 estimated "
                        "for this capture exceeds 4. Upgrade your plan.",
             "resource": "points", "used": 5, "limit": 4, "estimate": 2}

    def _refuse(*_a, **_k):
        raise _ha.HTTPException(status_code=402, detail=typed)

    with _mcp_team_context(tmp_path, monkeypatch):
        # the capture impl is imported INSIDE `tortoise_session_capture`, so the
        # module attribute is the seam this test patches.
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse)
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-12992-detail")
        st = _ha._get_onboarding_state("team-1727-mcp")
    assert result.get("status") == 402, result
    assert result.get("error") == typed["message"], (
        "the tool surface rendered a typed detail as something other than its "
        f"message: {result.get('error')!r}")
    stored = st.get("session_capture_last_error_claude")
    assert stored == typed["message"], (
        "the dashboard sub-line carries a Python repr instead of the message — "
        f"the REST half of this same detail would show {typed['message']!r}, "
        f"got {stored!r}")


def test_mcp_capture_429_publishes_the_class_and_the_wait(tmp_path, monkeypatch):
    """#11231: a typed 429 must let an MCP agent branch AND wait — not just read prose.

    REST publishes `detail.code` / `detail.retry_after` (and `Retry-After`) so a
    client branches on the class and waits the advertised delay. The MCP twin kept
    only the sentence, so the same refusal told a REST caller what to do and left an
    agent with "retry shortly" and no number — a third part it could not act on
    (#10183). A 429 carries no `Retry-After` HEADER on this surface at all, so the
    delay is unrecoverable unless the envelope publishes it.

    The class travels as `error_code`, NOT `code`: `code` is the numeric JSON-RPC
    vocabulary (`ERR_QUOTA = -32006`), and the door's class is a string — one field
    cannot hold both without one meaning changing (#12992's review, kept here). The
    assertion on `code` is what reds if someone "tidies" the string into it.
    """
    from tortoise.mcp_server import tortoise_session_capture

    typed = {
        "code": "ingest_rate_limited",
        "message": (
            "Too much data is being written by this team right now — retry shortly. "
            "Need a higher limit? email support@premiselabs.co"),
        "scope": "org",
        "resource": "capture_ingest_bytes",
        "used": 4096,
        "limit": 4096,
        "unit": "bytes/60s",
        "retry_after": 30,
    }

    def _refuse(*_a, **_k):
        raise _ha.HTTPException(status_code=429, detail=typed)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse)
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-typed")

    assert result.get("status") == 429, result
    assert result.get("error") == typed["message"], (
        "`error` must stay the sentence the refusal was worded as: "
        f"{result.get('error')!r}")
    assert result.get("error_code") == "ingest_rate_limited", (
        "an agent cannot branch on the refusal class without it: "
        f"{dict(result)!r}")
    assert result.get("retry_after") == 30, (
        "the wait is the one fact a 429 exists to convey, and this surface carries "
        f"no `Retry-After` header: {dict(result)!r}")
    assert result.get("scope") == "org" and result.get("used") == 4096, (
        f"the typed facts were dropped: {dict(result)!r}")
    assert result.get("code") is None, (
        "`code` is the numeric JSON-RPC vocabulary — a string class put there "
        f"changes one of the two meanings: {dict(result)!r}")

    # ⛔ THE CLASS HAS TWO HOUSE SPELLINGS, AND EITHER ONE MUST SURVIVE (review P2).
    # `hosted_api` publishes its string class as `error_code` at the control-plane
    # 503s — including `_capture_control_plane_unavailable`, which is wired onto THIS
    # capture path. Promoting only `detail["code"]` dropped the class from that one,
    # so the surface whose purpose is branchability could not be branched on.
    def _refuse_control_plane(*_a, **_k):
        raise _ha.HTTPException(
            status_code=503,
            detail={"error_code": "control_plane_unavailable",
                    "message": "Sign-in is temporarily unavailable"})

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_control_plane)
        control_plane = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-ec")

    assert control_plane.get("error_code") == "control_plane_unavailable", (
        "a refusal that spells its class `error_code` lost it on the way to the "
        f"agent: {dict(control_plane)!r}")

    # ⛔ AND A FIELD OUTSIDE THE HAND-PICKED SET SURVIVES (review P2). The first cut
    # promoted a 7-key allowlist, which silently dropped the capture points 402's
    # `estimate` — the ONE number that refusal exists to convey ("240 in use + 15
    # estimated exceeds 250") — from an envelope whose purpose is REST parity.
    points = {"code": "quota_exceeded", "message": "points limit reached",
              "resource": "points", "used": 240, "limit": 250, "estimate": 15}

    def _refuse_points(*_a, **_k):
        raise _ha.HTTPException(status_code=402, detail=points)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_points)
        quota = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-pts")

    assert quota.get("estimate") == 15, (
        "a typed field the allowlist did not name was dropped — REST would show "
        f"it: {dict(quota)!r}")
    assert quota.get("code") == -32006, (
        f"the 402 still carries the numeric quota code: {dict(quota)!r}")


def test_a_structured_detail_without_a_message_never_reaches_the_wire_as_a_repr(
        tmp_path, monkeypatch):
    """#11231: a detail is a PAYLOAD when it has no sentence — render JSON, never `repr`.

    Every refusal shape at this head happens to carry a `message`, which is why
    `detail.get("message") or detail` looked sufficient — and it was not: the
    `or detail` branch stringifies a dict to a Python repr (`'` quoting that no
    agent's parser reads). Measured through the capture tool before this fix:
    `{'code': 'ingest_rate_limited', 'scope': 'org', 'retry_after': 42}`.

    The same `str(detail)` stood at `tortoise_graph_set_recording`, which published
    a repr UNCONDITIONALLY for any dict detail — asserted here, because one renderer
    is only one contract if every surface uses it.
    """
    import json

    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_id, _current_scopes
    from tortoise.mcp_server import tortoise_session_capture

    unworded = {"code": "ingest_rate_limited", "scope": "org", "retry_after": 42}

    def _refuse(*_a, **_k):
        raise _ha.HTTPException(status_code=429, detail=unworded)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse)
        captured = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-repr")

    assert json.loads(captured["error"]) == unworded, (
        "a structured detail reached the agent unparseable — a Python repr, not "
        f"JSON: {captured['error']!r}")

    # A LIST is the same defect and not a hypothetical one: it is exactly FastAPI's
    # `detail` for a 422 validation error, and the old `str(detail)` repr'd it.
    listed = [{"loc": ["body", "harness"], "msg": "field required"}]

    def _refuse_list(*_a, **_k):
        raise _ha.HTTPException(status_code=422, detail=listed)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_list)
        listed_result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-list")

    assert json.loads(listed_result["error"]) == listed, (
        "a sequence detail reached the agent as a repr instead of JSON: "
        f"{listed_result['error']!r}")

    # A MAPPING that is not a `dict` is the shape that survived the first fix by being
    # re-encoded as its own repr INSIDE a JSON string (`"{'code': 'x'}"`), because
    # `json.dumps` serialises `dict`, not `Mapping` (review P2).
    import types

    proxied = types.MappingProxyType({"code": "graph_scope_denied"})

    def _refuse_mapping(*_a, **_k):
        raise _ha.HTTPException(status_code=403, detail=proxied)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_mapping)
        mapped = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-map")

    assert json.loads(mapped["error"]) == dict(proxied), (
        "a non-dict mapping was re-encoded as its own repr inside JSON: "
        f"{mapped['error']!r}")

    # ⛔ AND A NON-JSON VALUE MUST NOT TURN A REFUSAL INTO A CRASH (review P2). Both
    # halves of one envelope are rendered by the same normaliser: `bytes` decodes, a
    # `set` becomes a list and a non-finite float cannot emit the bare `NaN` strict JSON
    # rejects — so `json.loads` succeeds and the seam's own serialisation cannot raise.
    exotic = {"code": "weird", "blob": b"\xff\xfe", "tags": {"a", "b"},
              "ratio": float("nan"),
              # reserved: `_mcp_result_count` reads this key, so a REFUSAL must never
              # publish it — a non-null count on a failed call is a plausible wrong
              # number in the series whose contract is "exact or refused".
              "results": [1, 2, 3]}

    def _refuse_exotic(*_a, **_k):
        raise _ha.HTTPException(status_code=500, detail=exotic)

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_exotic)
        weird = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-exotic")

    parsed = json.loads(weird["error"])
    assert set(parsed) == {"code", "blob", "tags", "ratio", "results"}, (
        f"a non-JSON detail lost a key instead of being rendered: {weird['error']!r}")
    assert parsed["blob"] == "\ufffd\ufffd" and sorted(parsed["tags"]) == ["a", "b"], (
        f"a non-JSON value was not normalised: {weird['error']!r}")
    assert parsed["ratio"] == "nan", (
        f"a non-finite float left the message unparseable: {weird['error']!r}")
    assert "results" not in weird, (
        "a detail published a key the seam reads as a result count on a FAILED "
        f"call: {dict(weird)!r}")

    # ⛔ AND A PAYLOAD THAT DEFEATS THE READER IS STILL A REFUSAL, NOT A CRASH (review
    # P2). A virtually-registered `Mapping` has none of the ABC's `get`/`items` mixins;
    # the renderer and the typed block both degrade instead of raising out of the
    # `except` arm that runs them.
    from collections.abc import Mapping as _Mapping

    class _GetOnly:
        def __init__(self):
            self._d = {"code": "x"}

        def __getitem__(self, key):
            return self._d[key]

        def __len__(self):
            return len(self._d)

        def __iter__(self):
            return iter(self._d)

    _Mapping.register(_GetOnly)

    def _refuse_virtual(*_a, **_k):
        raise _ha.HTTPException(status_code=503, detail=_GetOnly())

    with _mcp_team_context(tmp_path, monkeypatch):
        monkeypatch.setattr(_ha, "_capture_session_impl", _refuse_virtual)
        virtual = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-11231-virtual")

    assert virtual.get("status") == 503 and isinstance(virtual.get("error"), str), (
        "a detail that defeats the reader crashed the tool instead of degrading to a "
        f"refusal: {dict(virtual)!r}")

    tok_org = _current_org_id.set("team-11231-repr")
    tok_scope = _current_scopes.set(["team:manage"])
    try:
        monkeypatch.setattr(
            _ha, "_apply_graph_recording_override",
            lambda *_a, **_k: (_ for _ in ()).throw(
                _ha.HTTPException(status_code=403, detail=unworded)))
        recording = mcp_server.tortoise_graph_set_recording(True)
    finally:
        _current_org_id.reset(tok_org)
        _current_scopes.reset(tok_scope)

    assert json.loads(recording["error"]) == unworded, (
        "`tortoise_graph_set_recording` published a repr for a dict detail: "
        f"{recording['error']!r}")


def test_the_in_flight_409_is_NOT_written_to_the_org_last_error_on_the_mcp_surface(
        tmp_path, monkeypatch):
    """#14700: the MCP twin of #3129's carve-out SKIPS the write for the in-flight 409.

    ⛔ WHY THIS ROW EXISTS. `test_both_surfaces_use_the_one_predicate`
    (`tests/test_14700_capture_in_flight_typed_refusal.py`) asserts the MCP call
    site MENTIONS `_is_capture_in_flight_refusal(` and does not carry the old
    equality compare — both assertions SURVIVE the mutant that keeps the call
    and deletes its `not`. Inverting it (`and not …` -> `and …`) in
    `tortoise_session_capture`'s in-flight guard makes the in-flight refusal satisfy the guard, so a
    server concurrency condition is painted on the dashboard as an org capture
    failure and — the worse half — every GENUINE failure stops being written
    (the predicate is False for the policy 409, the 403/402/503 details,
    everything): a silent blackout.

    The sibling row above catches that inversion from the OTHER direction (a
    real 402 must still be recorded), which is why the mutant is not invisible
    in this suite. THIS row pins the direction the carve-out exists for, so the
    MCP arm carries the same both-ways behavioural pair as REST
    (`tests/test_14700_capture_in_flight_typed_refusal.py`), and the polarity is
    no longer graded only by a sibling's opposite assertion.

    MUTATION THAT REDS THIS: delete the `not` in `tortoise_session_capture`'s in-flight
    guard (`and not _is_capture_in_flight_refusal(detail)`). The
    in-flight body then satisfies the guard, `_record_capture_last_error` is
    called, and a `session_capture_last_error_*` key appears where there must be
    none.
    """
    from tortoise.mcp_server import tortoise_session_capture

    body = _ha._capture_session_in_flight_body()

    def _refuse(*_a, **_k):
        raise _ha.HTTPException(
            status_code=409, detail=body,
            headers={"Retry-After": str(
                _ha._CAPTURE_SESSION_IN_FLIGHT_RETRY_AFTER_S)})

    # The reservation is a FUNCTION-LOCAL import inside the tool, so the
    # `hosted_api` attribute is the seam (the same seam `_capture_session_impl`
    # uses above).
    monkeypatch.setattr(_ha, "_reserve_capture_slot", _refuse)

    with _mcp_team_context(tmp_path, monkeypatch):
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-14700-inflight")
        st = _ha._get_onboarding_state("team-1727-mcp")

    # Precondition: this IS the in-flight refusal, not some other refusal — a row
    # that skipped the write for the wrong exception would prove nothing.
    assert result.get("status") == 409, result
    assert result.get("error") == body["message"], result
    assert _ha._is_capture_in_flight_refusal(body)
    leaked = {k: v for k, v in st.items()
              if k.startswith("session_capture_last_error_") and v is not None}
    assert leaked == {}, (
        "the in-flight 409 was written to the org-visible last-error state on the "
        "MCP surface — a server concurrency condition is being painted on the "
        "dashboard as a capture failure (#3129's carve-out, #14700): "
        f"{leaked}")
    # The state seeds every harness key to None at onboarding, so the filter above
    # is what discriminates; this names the harness this row drove, so a future
    # seed change cannot make the row pass by addressing nothing.
    assert st.get("session_capture_last_error_claude") is None


def _override_capture_org(org: dict):
    """Temporarily serve `org` as the authenticated team for /v1/sessions."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        previous = app.dependency_overrides.get(get_current_org)
        app.dependency_overrides[get_current_org] = lambda: dict(org)
        try:
            yield
        finally:
            if previous is None:
                app.dependency_overrides.pop(get_current_org, None)
            else:
                app.dependency_overrides[get_current_org] = previous

    return _ctx()


def test_capture_missing_max_points_fails_closed(consent_client, monkeypatch):
    """#10133: the capture door's fail-closed limits-presence check binds on
    `max_points` — the limit that actually binds on this lane — and runs on
    EVERY capture path: normal, extraction-disabled store-only (#4258), keyless
    store-only (#3892) and an unreadable value.

    A degraded limits dict missing `max_points` must 500 (`Quota check failed`),
    never silently become unlimited; `max_sessions` is not consulted (sessions
    are unlimited for every tier, #4010).
    """
    _opt_in()
    degraded = {k: v for k, v in _CONSENT_TEAM.items() if k != "max_points"}

    # (1) normal capture (extraction armed, estimate gate above passes)
    with _override_capture_org(degraded):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV, "session_id": "s-degraded-normal",
                  "harness": "claude"})
    assert r.status_code == 500, r.text
    assert "max_points" in _detail_text(r), r.text

    # (2) extraction-disabled store-only (#4258)
    _ha._update_onboarding_state(_CONSENT_TEAM["org_id"], capture_extract=False)
    with _override_capture_org(degraded):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV, "session_id": "s-degraded-disabled",
                  "harness": "claude"})
    assert r.status_code == 500, r.text
    assert "max_points" in _detail_text(r), r.text

    # (3) keyless store-only (#3892): no provider key and no mock seam
    for env_name in (*provider_routing_env_names(), "TORTOISE_SESSION_LLM_MOCK"):
        monkeypatch.delenv(env_name, raising=False)
    with _override_capture_org(degraded):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV, "session_id": "s-degraded-keyless",
                  "harness": "claude"})
    assert r.status_code == 500, r.text
    assert "max_points" in _detail_text(r), r.text

    # (4) an unreadable max_points value is the same fail-closed class (#4051)
    unreadable = {**_CONSENT_TEAM, "max_points": "not-a-number"}
    with _override_capture_org(unreadable):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV, "session_id": "s-degraded-unreadable",
                  "harness": "claude"})
    assert r.status_code == 500, r.text
    assert "max_points" in _detail_text(r), r.text

    assert _session_count() == 0, (
        "a fail-closed limits refusal must write no Session on any path")


def test_capture_valid_limits_omitting_max_sessions_succeeds(consent_client):
    """#10133: a valid limits dict that OMITS `max_sessions` (the vacuous
    `sessions` proxy is gone) succeeds cleanly on normal and store-only paths,
    with no 500."""
    _opt_in()
    no_sessions_key = {
        k: v for k, v in _CONSENT_TEAM.items() if k != "max_sessions"}

    with _override_capture_org(no_sessions_key):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV, "session_id": "s-nosessions-normal",
                  "harness": "claude"})
    assert r.status_code == 200, r.text

    _ha._update_onboarding_state(_CONSENT_TEAM["org_id"], capture_extract=False)
    with _override_capture_org(no_sessions_key):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV_B,
                  "session_id": "s-nosessions-store-only",
                  "harness": "claude"})
    assert r.status_code == 200, r.text
    assert _session_count() == 2, "both captures must have been stored"


def test_store_only_skips_extraction_allowance(consent_client, monkeypatch):
    monkeypatch.setattr("tortoise.metering.get_capture_usage",
                        lambda *a, **kw: pytest.fail("store-only read extraction usage"))
    _opt_in()
    _ha._update_onboarding_state(_CONSENT_TEAM["org_id"], capture_extract=False)
    armed = {**_CONSENT_TEAM, "max_extraction_tokens": 0}
    with _override_capture_org(armed):
        r = consent_client.post(
            "/v1/sessions",
            json={"conversation": _CONV,
                  "session_id": "s-allowance-store-only", "harness": "claude"})
    assert r.status_code == 200, r.text
    assert _session_count() == 1


@pytest.mark.parametrize(("tier", "total", "reason", "copy"), [
    ("free", 500_000, "starter", "paid plan"),
    ("solo", 2_500_001, "monthly", "2030-02-01"),
    ("free", None, "meter-unavailable", "couldn't check usage"),
])
def test_capture_processing_paused_stores_turns(
        consent_client, monkeypatch, tier, total, reason, copy):
    from tortoise import metering, pricing

    _opt_in()
    faults = []
    monkeypatch.setattr(metering, "report_extraction_read_fault",
                        lambda *args: faults.append(args))
    def usage(oid, *, lifetime, check_drops):
        assert lifetime == (tier == "free") and check_drops
        return {"measured": True, "capture_tokens_total": total,
                "period_end": "2030-02-01T00:00:00Z"}

    monkeypatch.setattr(metering, "get_capture_usage", usage)
    org = {**_CONSENT_TEAM, "tier": tier, "max_points": 0,
           "max_extraction_tokens": pricing.extraction_limits(tier)["max_extraction_tokens"]}
    with _override_capture_org(org):
        r = consent_client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": "s-paused", "harness": "claude"})
    assert r.status_code == 200, r.text
    receipt = r.json()
    assert receipt["extraction_mode"] == "processing-paused"
    assert receipt["processing_pause_reason"] == reason
    assert receipt["extracted"] == 0
    warnings = " ".join(receipt["warnings"])
    assert copy in warnings and "Nothing is lost" in warnings
    assert "upgrade" not in warnings.lower()
    if reason == "starter":
        assert receipt.get("billing_url") == _ha.BILLING_URL
        assert _ha.BILLING_URL in warnings
    else:
        assert "billing_url" not in receipt
    assert bool(faults) == (total is None)
    rows = _graph().g.query(
        "MATCH (s:Session {id:'s-paused'})-[:CONTAINS]->(t:Point) "
        "RETURN s.capture_ok, s.capture_extractor, count(t)").result_set
    assert rows[0] == [False, "processing-paused", len(_CONV)]
    from tortoise.session_projection import session_extraction_status

    assert session_extraction_status(*rows[0][:2])["status"] == "stored"
    assert receipt["filing"]["verdict"] == "not_applicable"
    if reason == "starter":
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        replay = consent_client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": "s-paused", "harness": "claude"})
        assert replay.json()["extraction_mode"] == "replayed"
        assert _ha._CAPTURE_PAUSED_REPLAY_WARNING in replay.json()["warnings"]


def test_capture_replay_remains_ungated_by_max_points_estimate(consent_client, monkeypatch):
    """#10133: a replay (zero new writes) is never 402-blocked by the
    `max_points` estimate gate — the capture door's new presence check only
    validates the limit, it does not count or refuse on it."""
    _opt_in()
    payload = {"conversation": _CONV, "session_id": "s-replay-maxpoints",
               "harness": "claude"}
    r1 = consent_client.post("/v1/sessions", json=payload)
    assert r1.status_code == 200, r1.text
    # A valid, readable, exhausted cap: a fresh capture would 402, but a replay
    # skips the estimate gate and must succeed.
    monkeypatch.setattr("tortoise.metering.get_capture_usage",
                        lambda *a, **kw: pytest.fail("replay read extraction usage"))
    with _override_capture_org({**_CONSENT_TEAM, "max_points": 0, "max_extraction_tokens": 0}):
        r2 = consent_client.post("/v1/sessions", json=payload)
    assert r2.status_code == 200, r2.text
    assert r2.json()["extraction_mode"] == "replayed", r2.json()
    assert _session_count() == 1, "a replay must mint zero new Sessions"


def test_mcp_capture_missing_max_points_fails_closed(tmp_path, monkeypatch):
    """#10133: the MCP capture bridge carries `max_points` only when the
    resolved limits dict actually carries it, so a degraded dict fails closed
    (500 naming `max_points`) instead of becoming an unlimited capture — while
    a valid dict that merely omits `max_sessions` succeeds.

    Mutation this REDs: synthesize `max_points` in the bridge
    (`org["max_points"] = limits.get("max_points")`) and the degraded leg
    serves an unlimited capture.
    """
    from tortoise.mcp_auth import _current_org_id, _current_org_limits
    from tortoise.mcp_server import tortoise_session_capture
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    org_id = "team-10133-mcp"
    with patched_tortoise_sdk(str(tmp_path / "mcp-10133.db")):
        _provision_team(org_id)
        tok_t = _current_org_id.set(org_id)
        # Degraded `mcp_auth` shape: no resolved limit at all.
        tok_l = _current_org_limits.set({"org_id": org_id, "tier": "free"})
        try:
            result = tortoise_session_capture(
                conversation=_CONV, harness="pi", session_id="s-10133-degraded")
        finally:
            _current_org_limits.reset(tok_l)
        assert result.get("status") == 500, result
        assert "max_points" in str(result.get("error", "")), result

        # Valid limits dict that omits `max_sessions` (sessions unlimited,
        # #4010): succeeds with no 500.
        tok_l = _current_org_limits.set(
            {"org_id": org_id, "tier": "free", "max_points": 100000})
        try:
            ok = tortoise_session_capture(
                conversation=_CONV, harness="pi", session_id="s-10133-ok")
        finally:
            _current_org_limits.reset(tok_l)
            _current_org_id.reset(tok_t)
    assert not ok.get("error"), ok
    assert ok.get("session_id") == "s-10133-ok", ok


def test_mcp_capture_bridge_carries_the_allowance_keys(tmp_path, monkeypatch):
    """A zero balance must reach the MCP lane and pause extraction."""
    from tortoise.mcp_auth import _current_org_id, _current_org_limits
    from tortoise.mcp_server import tortoise_session_capture
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with patched_tortoise_sdk(str(tmp_path / "mcp-allowance-body.db")):
        _provision_team("team-9567-allowance")
        tok_t = _current_org_id.set("team-9567-allowance")
        # A synthetic allowance (D11/D12's "an allowance configured"): zero
        # tokens, so the ledger's own zero reading is AT the allowance.
        tok_l = _current_org_limits.set(
            {"org_id": "team-9567-allowance", "tier": "free",
             "max_points": 100000, "max_sessions": None,
             "max_extraction_tokens": 0})
        try:
            result = tortoise_session_capture(
                conversation=_CONV, harness="pi", session_id="s-allowance")
        finally:
            _current_org_id.reset(tok_t)
            _current_org_limits.reset(tok_l)
    assert result["extraction_mode"] == "processing-paused", result
    assert result["processing_pause_reason"] == "starter"


def test_mcp_capture_bridge_refuses_when_the_allowance_gate_cannot_import(
        tmp_path, monkeypatch):
    """#9567 D12: a capture whose allowance gate cannot be LOADED is REFUSED in
    the documented fail-closed shape — never served, and never an unmapped
    ImportError/500 escaping the tool.

    The gate's drift check is deliberately loud AT IMPORT (a renamed/removed
    declared dimension raises ``_dimension()``), so the import is the one place
    that loudness can reach a caller; `quota.enforce_org_limit` already wraps the
    SAME import to keep it inside ``QuotaCheckError`` (#4051). The MCP bridge
    used a bare import, which escaped as an exception out of the tool.

    Mutation this REDs: drop the ``try/except`` around the bridge's
    ``from tortoise.allowance_gate import …`` and the simulated import failure
    propagates out of ``tortoise_session_capture`` instead of the refusal dict.
    """
    import sys

    from tortoise.mcp_auth import _current_org_id, _current_org_limits
    from tortoise.mcp_server import tortoise_session_capture
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with patched_tortoise_sdk(str(tmp_path / "mcp-gate-import.db")):
        _provision_team("team-9567-gateimport")
        tok_t = _current_org_id.set("team-9567-gateimport")
        tok_l = _current_org_limits.set(
            {"org_id": "team-9567-gateimport", "tier": "free",
             "max_points": 100000, "max_sessions": None})
        # A failed module load, exactly as an import-time drift raises it.
        monkeypatch.setitem(sys.modules, "tortoise.allowance_gate", None)
        try:
            result = tortoise_session_capture(
                conversation=_CONV, harness="pi", session_id="s-gateimport")
        finally:
            _current_org_id.reset(tok_t)
            _current_org_limits.reset(tok_l)
    assert result.get("status") == 500, result
    assert "capture allowance gate unavailable" in str(result.get("error", "")), result


def test_session_capture_tool_stdio_honest_error(tmp_path, monkeypatch):
    """Task 13: stdio (no team context / selfhost) → honest 'requires hosted
    mode' error — no local fallback that bypasses the gates."""
    from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id
    from tortoise.mcp_server import tortoise_session_capture
    tok = _current_org_id.set(SELFHOST_ORG_ID)
    try:
        result = tortoise_session_capture(conversation=_CONV, harness="claude")
    finally:
        _current_org_id.reset(tok)
    assert "error" in result, result
    assert "hosted mode" in result["error"], result


# ── #4288: the per-org capture_extract setting on the AGENT-FACING surface ───
# #4258 landed the setting on the hosted REST route + the dashboard. #4288
# tracks the MCP/SDK surface. The WRITE half (a tool parameter or a state-PATCH
# tool) is owner-gated — a frozen-baseline re-cut, per #4288 and the #4282
# mandate — so it is NOT implemented here and NOT asserted. What these two
# tests pin is the non-gated half that was previously UNPROVEN: the MCP capture
# tool already HONOURS the setting (OFF = store, never refuse), and the setting
# is already READABLE through the existing agent-facing onboarding tool.

def test_session_capture_tool_honours_capture_extract_off_4288(tmp_path, monkeypatch):
    """#4288: with the per-org setting OFF (#4258, owner ruling on #3892), a
    capture through the MCP tool still STORES the session and its turns — never
    a refusal — and skips extraction, reporting that under its OWN
    ``extraction-disabled`` mode.

    WHY THIS IS NOT REDUNDANT WITH #4258's TESTS: those drive the REST route
    (``client.post("/v1/sessions")``) only. The MCP tool is a SEPARATE served
    surface — its own slot reservation, offload hand-off and receipt plumbing —
    and it is the surface agents actually capture through. An MCP-lane
    regression that extracted anyway would silently contradict the user's
    explicit opt-out on the path they use, and no existing test would catch it.

    The provider IS configured (the mock seam), so the user setting is the ONLY
    reason extraction is skipped — this is the guard against routing the OFF
    state through the keyless ``no-provider`` reason.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.mcp_server import tortoise_session_capture

    org = "team-4288-mcp"
    sid = "s-4288-extract-off"
    marker = "captureextractoffmcpzzq"
    with _mcp_team_context(tmp_path, monkeypatch, org_id=org):
        assert ha_mod._llm_provider_available() is True
        ha_mod._update_onboarding_state(org, capture_extract=False)

        result = tortoise_session_capture(
            conversation=[{"role": "user", "content": (
                f"we decided the {marker} session stores but does not extract")}],
            harness="pi", session_id=sid)

        # (1) never refused; the receipt is truthful under its OWN mode — not
        # folded into "llm" (a false claim) or "no-provider" (a false reason).
        assert not result.get("error"), result
        assert result["extraction_mode"] == "extraction-disabled", result
        assert result["extracted"] == 0, result
        assert result["turns"] == 1, result
        warnings = " ".join(result["warnings"])
        assert "capture_extract" in warnings, warnings
        assert "STORED" in warnings, warnings

        # The filing-quality block reports ``not_applicable`` (#15138): the
        # disabled-extraction mode ran no extraction, so it must not be a
        # measured zero.
        assert result["filing"]["verdict"] == "not_applicable", result["filing"]
        assert "no extraction ran" in result["filing"]["reason"], result["filing"]

        # (2) the capture LANDED: the Session and its turn Point exist …
        proj = ha_mod._make_sdk(namespace=org)._get_proj()
        assert proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point) RETURN count(t)",
            params={"sid": sid}).result_set[0][0] == 1
        # … and NO extracted (non-episodic) point was minted.
        assert proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
            "WHERE p.is_episodic IS NULL OR p.is_episodic = false RETURN count(p)",
            params={"sid": sid}).result_set[0][0] == 0

        # (3) the durable lane separates the USER setting ("disabled") from the
        # transient keyless reason ("none", #4258), so a later re-capture with
        # the setting back ON re-attempts extraction (#2335 TRUE retry).
        row = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
            params={"sid": sid}).result_set[0]
        assert row[0] is False and row[1] == "disabled", row

        # (4) the MCP surface wrote its own per-harness receipt — the
        # agent-facing evidence the dashboard row reads.
        st = ha_mod._get_onboarding_state(org)
        assert st.get("session_capture_receipt_pi"), st


def test_onboarding_state_tool_reads_capture_extract_4288(tmp_path, monkeypatch):
    """#4288, READ half: the setting is readable on an AGENT surface, but not
    through a dedicated read tool any more.

    ``tortoise_onboarding_state`` was the reader this test was written against;
    it left the MCP surface in #4282 Phase 3.2. The SURVIVING reader is
    ``tortoise_manage_sources(action="list")``, whose ``onboarding`` key returns
    this projection verbatim — and note it is admin-tier, so a ``graphs:read``
    key is refused and must use ``GET /v1/onboarding/state`` instead. The test
    below still drives the HANDLER directly (its body is unchanged and still
    shipped), which is what makes the polarity claim measurable; it no longer
    proves the MCP surface advertises a dedicated read.

    The WRITE half (a parameter on the capture tool, or a state-PATCH tool) is
    the owner-gated remainder tracked on #4288.

    Polarity (#4258): an older stored state with the key ABSENT must read ON,
    never OFF — so the first read happens on a team whose stored state is ``{}``.
    """
    from tortoise.mcp_server import tortoise_onboarding_state

    with _mcp_team_context(tmp_path, monkeypatch, org_id="team-4288-read",
                           seed_recording=False) as org:
        # a team provisioned BEFORE the setting existed (stored state ``{}``)
        default_state = tortoise_onboarding_state()
        assert default_state.get("capture_extract") is True, default_state

        _ha._update_onboarding_state(org, capture_extract=False)
        off_state = tortoise_onboarding_state()
        assert off_state.get("capture_extract") is False, off_state


# ═══════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 2) — Session.actor_user_id stamp (MCP-lane + SDK
# mirror). The capture tool calls the impl DIRECTLY in-thread (no HTTP
# portal), so the sdk._current_actor_user_id ContextVar set here is visible
# to the impl's ``_merge_sets`` actor clause — the MCP middleware sets the
# SAME var (mcp_auth.TeamResolutionMiddleware), so the real-auth path and
# this seam are byte-identical on the var. The hosted REST stamp is covered
# by the real-auth-face E2E tests (Task 6) — the DI-override fixture is
# NEVER used for E2E-5 (#2600 constraint), and the REST impl reads the
# actor from the RESOLVED team dict (registry/session branches alias it),
# not from a test-set var.

def _session_actor(org_id: str, session_id: str):
    rows = _ha._make_sdk(namespace=org_id)._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
        params={"sid": session_id},
    ).result_set
    return rows[0][0] if rows and rows[0] else None


_ACTOR_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_ACTOR_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def test_mcp_capture_stamps_resolved_actor(tmp_path, monkeypatch):
    """#2600 Task 2 (MCP lane): a capture through tortoise_session_capture
    with the middleware actor var set writes Session.actor_user_id — the
    coalesce clause fires (fresh session, actor present) and the graph node
    carries the canonical UUID."""
    from tortoise.sdk import _current_actor_user_id
    with _mcp_team_context(tmp_path, monkeypatch):
        from tortoise.mcp_server import tortoise_session_capture
        tok = _current_actor_user_id.set(_ACTOR_A)
        try:
            result = tortoise_session_capture(
                conversation=_CONV, harness="pi", session_id="s-mcp-2600-a")
            stamped = _session_actor("team-1727-mcp", "s-mcp-2600-a")
        finally:
            _current_actor_user_id.reset(tok)
    assert result.get("session_id") == "s-mcp-2600-a", result
    assert not result.get("error"), result
    assert stamped == _ACTOR_A, f"actor stamp missing: {stamped}"


def test_mcp_capture_actor_first_writer_wins_on_repost(tmp_path, monkeypatch):
    """#2600 Task 2 (MCP lane, coalesce): a re-POST of the SAME session_id
    by a DIFFERENT actor never overwrites — Session.actor_user_id keeps the
    FIRST writer (fresh-capture mint + idempotent MERGE no-op)."""
    from tortoise.sdk import _current_actor_user_id
    with _mcp_team_context(tmp_path, monkeypatch):
        from tortoise.mcp_server import tortoise_session_capture
        tok = _current_actor_user_id.set(_ACTOR_A)
        try:
            r1 = tortoise_session_capture(
                conversation=_CONV, harness="claude",
                session_id="s-mcp-2600-fww")
            assert not r1.get("error"), r1
            _current_actor_user_id.reset(tok)
            tok = _current_actor_user_id.set(_ACTOR_B)
            r2 = tortoise_session_capture(
                conversation=_CONV, harness="claude",
                session_id="s-mcp-2600-fww")
            assert not r2.get("error"), r2
            stamped = _session_actor("team-1727-mcp", "s-mcp-2600-fww")
        finally:
            _current_actor_user_id.reset(tok)
    assert stamped == _ACTOR_A, \
        "re-POST by a different actor must NOT overwrite the first writer"


def test_mcp_capture_no_actor_leaves_session_unattributed(tmp_path, monkeypatch):
    """#2600 Task 2 (MCP lane, negative): actor var UNSET (embedded/
    self-host-shaped captures have no server-resolved human) → the Session
    node is written WITHOUT actor_user_id (byte-identical legacy shape — no
    clause fires, no property present)."""
    with _mcp_team_context(tmp_path, monkeypatch):
        from tortoise.mcp_server import tortoise_session_capture
        result = tortoise_session_capture(
            conversation=_CONV, harness="claude", session_id="s-mcp-2600-none")
        # Read INSIDE the patched-SDK context (the TORTOISE_DB_PATH pin is
        # popped at exit — a post-exit _make_sdk resolves a different DB).
        stamped = _session_actor("team-1727-mcp", "s-mcp-2600-none")
    assert not result.get("error"), result
    # Assert PROPERTY ABSENCE, not None-value (a property key set to null
    # would be the drift this test exists to catch).
    assert stamped is None


def test_sdk_mirror_capture_stamps_actor_from_contextvar(tmp_path, monkeypatch):
    """#2600 Task 2 (SDK-mirror parity): the SDK capture_session MERGE
    reads the SAME ContextVar (hosted session plane sets it before the SDK
    mirror call) — actor present → Session.actor_user_id stamped;
    re-POST by another actor keeps the first writer."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    from tortoise.sdk import TortoiseSDK, _current_actor_user_id
    sdk = TortoiseSDK(db_path=str(tmp_path / "mirror.db"))
    tok = _current_actor_user_id.set(_ACTOR_A)
    try:
        r1 = sdk._capture_session(
            [{"role": "user", "content": "mirror stamp test."},
             {"role": "assistant", "content": "confirmed."}],
            session_id="s-mirror-2600")
        assert r1["ok"] is True, r1
        _current_actor_user_id.reset(tok)
        tok = _current_actor_user_id.set(_ACTOR_B)
        r2 = sdk._capture_session(
            [{"role": "user", "content": "mirror stamp test."},
             {"role": "assistant", "content": "confirmed."}],
            session_id="s-mirror-2600")
        assert r2["ok"] is True, r2
    finally:
        _current_actor_user_id.reset(tok)
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
        params={"sid": "s-mirror-2600"}).result_set
    assert rows and rows[0][0] == _ACTOR_A, \
        f"SDK mirror first-writer-wins violated: {rows}"


def test_sdk_mirror_capture_no_actor_legacy_shape(tmp_path, monkeypatch):
    """#2600 Task 2 (SDK-mirror negative): var unset → embedded/local
    capture_session writes the Session with NO actor_user_id property
    (legacy byte-shape — nothing about the local path changes)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(db_path=str(tmp_path / "mirror-none.db"))
    r = sdk._capture_session(
        [{"role": "user", "content": "unattributed mirror capture."},
         {"role": "assistant", "content": "roger."}],
        session_id="s-mirror-none-2600")
    assert r["ok"] is True, r
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
        params={"sid": "s-mirror-none-2600"}).result_set
    assert rows and rows[0][0] is None, \
        f"unattributed mirror must leave actor_user_id ABSENT: {rows}"


# ═══════════════════════════════════════════════════════════════════════════
# W5 Phase E (#2104, S11) — ingestion-toggle disclosure marker data.
# The S11 409 gate / per-harness last-error / toggle read-write contract were
# shipped by #1927 + W5 Phase A/B and are covered above — Phase E ships ONLY
# the missing disclosure marker DATA (`surfaced`, §3.2.2 vocabulary) on the
# capture receipt + a REST+MCP single-enforcement drift-proof test.

def _graph_point_ids(proj) -> set:
    rows = proj.g.query(
        "MATCH (n:Point) RETURN n.id").result_set
    return {r[0] for r in rows}


def test_phase_e_surfaced_disclosure_marker_graph_truth(consent_client):
    """S11 disclosure marker data: a fresh capture's write-verb receipt
    carries ``surfaced`` — one entry per memory item THIS capture added
    (N = len = the disclosure count). Graph-truth only (anti-gaming): every
    entry's point_id is a minted claim the graph actually holds post-write
    (verified via the enrichment facts), every label is a deterministic
    content-derived label, and a folded (content_hash_hit) claim never
    appears."""
    from tortoise.write_verb import DEDUP_NEW
    _opt_in(enabled=True)
    r = consent_client.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude",
                                  "session_id": "s-phase-e-marker"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["protocol_version"] == "memory_write_v1", \
        "the disclosure marker rides the frozen write verb"
    assert "surfaced" in body, body.keys()
    points = body["points"]
    assert points, "fresh capture must mint claims"
    proj = _graph()
    g_ids = _graph_point_ids(proj)
    by_id = {p["id"]: p for p in points}
    surfaced = body["surfaced"]
    assert surfaced, "a fresh minted capture must expose marker data"
    assert len(surfaced) == len([p for p in points
                                 if p.get("dedup", DEDUP_NEW) == DEDUP_NEW]), (
        "N = len(surfaced) must equal the graph-verified minted count")
    for entry in surfaced:
        assert entry["point_id"] in by_id, \
            f"surfaced entry must name a point in this capture: {entry}"
        assert entry["point_id"] in g_ids, \
            f"surfaced entry must be graph-verified (present post-write): {entry}"
        assert by_id[entry["point_id"]].get("dedup", DEDUP_NEW) == DEDUP_NEW, \
            f"a folded claim must never be counted as added: {entry}"
        assert entry["label"], entry
        assert len(entry["label"]) <= 48, entry


def test_phase_e_surfaced_empty_on_replay(consent_client):
    """S11 disclosure marker data: a replay (re-POST same session_id —
    extraction skipped, 0 new nodes) reports ``surfaced: []`` — nothing was
    added, never a fabricated count."""
    _opt_in(enabled=True)
    payload = {"conversation": _CONV, "harness": "claude",
               "session_id": "s-phase-e-replay"}
    r1 = consent_client.post("/v1/sessions", json=payload)
    assert r1.status_code == 200, r1.text
    assert r1.json()["surfaced"], "first capture mints items"
    r2 = consent_client.post("/v1/sessions", json=payload)
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["extraction_mode"] == "replayed", b2
    assert b2["extracted"] == 0, b2
    assert b2["surfaced"] == [], \
        "a replay adds zero memory items — surfaced must be empty"


def test_phase_e_surfaced_cross_session_reingest_counts_zero_added(sdk):
    """S11 disclosure marker data (sdk mirror byte-parity): re-capturing the
    SAME content in a NEW session is a content-hash re-ingest — per-point
    content_hash_hit verdicts, ZERO new nodes, and ``surfaced: []`` (the
    canonical pre-existed; this capture added no memory item)."""
    from tortoise.write_verb import DEDUP_CONTENT_HASH_HIT, DEDUP_NEW
    conv = [
        {"role": "user",
         "content": "The database schema needs normalization before the release."},
        {"role": "user", "content": "ok"},
    ]
    r1 = sdk._capture_session(conv)
    assert r1["points"], r1
    assert all(p["dedup"] == DEDUP_NEW for p in r1["points"])
    assert r1["surfaced"], "first ingest must expose the marker data"
    assert len(r1["surfaced"]) == len(r1["points"])
    # same content, fresh auto session id → cross-session content-hash re-ingest
    r2 = sdk._capture_session(conv)
    assert r2["points"] and all(
        p["dedup"] == DEDUP_CONTENT_HASH_HIT for p in r2["points"]), [
        p["dedup"] for p in r2["points"]]
    assert r2["surfaced"] == [], \
        "a content-hash re-ingest adds no memory item — surfaced must be empty"
    assert {p["id"] for p in r1["points"]} == {p["id"] for p in r2["points"]}


def test_phase_e_surfaced_m2_in_capture_fold_counts_minted_once(sdk, monkeypatch):
    """S11 disclosure marker data (m2 lane): an in-capture repeat folds onto
    the canonical (content_hash_hit, 0 duplicate nodes) — ``surfaced`` counts
    the single MINTED item once, never the folded echo."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user",
         "content": "The database schema needs normalization before the release."},
        {"role": "assistant",
         "content": "The database schema needs normalization before the release."},
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == ["new", "content_hash_hit"], verdicts
    surfaced = res["surfaced"]
    assert len(surfaced) == 1, \
        "only the minted canonical counts — folded echoes never surface"
    assert surfaced[0]["point_id"] == res["points"][0]["id"]
    g_ids = _graph_point_ids(sdk._get_proj())
    assert surfaced[0]["point_id"] in g_ids, "graph-truth only"


def test_phase_e_rest_mcp_same_flag_drift_proof(tmp_path, monkeypatch):
    """S11 'can never drift' — ONE team, ONE flag state, both consumer
    surfaces through the SAME shared ``_capture_session_impl``: recording OFF
    ⇒ REST POST → 409 AND MCP tortoise_session_capture → {status: 409} with
    the SAME detail text; neither writes a Session; each harness's per-harness
    last-error is recorded. Recording ON ⇒ both 2xx with ``surfaced`` marker
    data + per-harness receipts."""
    from tortoise.hosted_api import get_current_org as _get_current_team
    from tortoise.mcp_auth import (
        _current_org_id,
        _current_org_limits,
        _transport_mode,
    )
    from tortoise.mcp_server import tortoise_session_capture

    org_id = "team-phase-e-drift"
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    # m2 lane: claims are echo-derived from each conversation's OWN content,
    # so the REST and MCP captures below mint DISTINCT claims (the v2 mock is
    # fully deterministic — any two captures would content-hash-fold onto the
    # same canonical, which would make the MCP leg honestly report
    # surfaced: [] and prove nothing about marker data on the MCP path).
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    with patched_tortoise_sdk(str(tmp_path / "drift.db")):
        _provision_team(org_id)
        _opt_in(org_id, enabled=False)  # OFF first
        team = {"org_id": org_id, "tier": "free", "key_id": "k-1727",
                "legacy_full_access": True, "max_points": 100000,
                "max_sessions": None}
        app.dependency_overrides[_get_current_team] = lambda: dict(team)
        tok_t = _current_org_id.set(org_id)
        tok_l = _current_org_limits.set(
            {"org_id": org_id, "tier": "free", "max_points": 100000,
             "max_sessions": None})
        tok_m = _transport_mode.set("http")
        try:
            with verdict_client(app) as tc:
                # OFF: both surfaces reject with the SAME 409 state-conflict.
                r = tc.post("/v1/sessions",
                            json={"conversation": _CONV, "harness": "claude"})
                assert r.status_code == 409, r.text
                rest_detail = _detail_text(r)
                mcp_res = tortoise_session_capture(
                    conversation=_CONV, harness="pi")
                assert mcp_res.get("status") == 409, mcp_res
                assert rest_detail == mcp_res.get("error"), (
                    "REST + MCP must surface the SAME recording-off message "
                    f"(shared impl): REST={rest_detail!r} MCP={mcp_res!r}")
                assert "disabled" in rest_detail
                assert _session_count(org_id) == 0, \
                    "recording OFF must not write a Session on either surface"
                st = _state(org_id)
                assert st.get("session_capture_last_error_claude"), \
                    "REST 409 must record its per-harness last error"
                assert st.get("session_capture_last_error_pi"), \
                    "MCP 409 must record its per-harness last error"
                assert st.get("session_capture_receipt_claude") is None
                assert st.get("session_capture_receipt_pi") is None
                # ON: both surfaces capture with the disclosure marker.  The
                # MCP capture uses DIFFERENT content so it genuinely mints
                # (a same-content re-capture would be a content-hash fold and
                # honestly report surfaced: [] — that anti-gaming is pinned in
                # test_phase_e_surfaced_cross_session_reingest_counts_zero_added).
                _opt_in(org_id, enabled=True)
                r2 = tc.post("/v1/sessions",
                             json={"conversation": _CONV, "harness": "claude",
                                   "session_id": "s-drift-rest"})
                assert r2.status_code == 200, r2.text
                assert r2.json()["surfaced"], r2.json()
                mcp_res2 = tortoise_session_capture(
                    conversation=_CONV_B, harness="pi",
                    session_id="s-drift-mcp")
                assert not mcp_res2.get("error"), mcp_res2
                assert mcp_res2.get("surfaced"), mcp_res2
                assert mcp_res2.get("protocol_version") == "memory_write_v1"
                st2 = _state(org_id)
                assert st2.get("session_capture_receipt_claude"), st2
                assert st2.get("session_capture_receipt_pi"), st2
                assert st2.get("session_capture_last_error_claude") is None
                assert st2.get("session_capture_last_error_pi") is None
        finally:
            _current_org_id.reset(tok_t)
            _current_org_limits.reset(tok_l)
            _transport_mode.reset(tok_m)



def test_phase_e_sdk_mirror_verification_fail_open_omits_marker(sdk, monkeypatch):
    """P2-2 (review): the SDK mirror's post-write verification read is
    fail-open — a verification-read failure must NEVER fabricate a marker
    count: ``surfaced: []`` + an additive warning, capture still commits."""
    conv = [
        {"role": "user",
         "content": "The database schema needs normalization before the release."},
        {"role": "user", "content": "ok"},
    ]
    proj = sdk._get_proj()
    # The guarded wrapper (proj.g) is read-only; patch the RAW graph handle
    # (precedent: test_search_engine.py:304 / test_capture_session.py:3774).
    raw = proj.g._g
    real_query = raw.query

    def failing_query(query, params=None, timeout=None):
        # Only the post-write enrichment/verification read fails — every
        # other capture write/read proceeds, so the capture commits and the
        # marker + verb enrichment are the ONLY degraded surfaces. The
        # dirty-root classifier also reads Point ids before commit.
        if (query.startswith("MATCH (n:Point) WHERE n.id IN $ids RETURN n.id")
                and "n.pointKind" in query and "n.posterior_alpha" in query):
            raise RuntimeError("simulated verification read failure")
        return real_query(query, params=params, timeout=timeout)

    monkeypatch.setattr(raw, "query", failing_query)
    res = sdk._capture_session(conv)
    assert res["points"], "the capture itself commits"
    assert res["surfaced"] == [], (
        "a failed verification read must omit the marker, never fabricate it")
    assert any("write-verb enrichment read failed" in w for w in res["warnings"]), \
        res["warnings"]
    # The verb (S12) survives a failed enrichment read: un-enriched points are
    # reported honestly and the status downgrades to partial — never a
    # fabricated live/new claim (anti-gaming).
    assert res["protocol_version"] == "memory_write_v1", res
    assert res["status"] == "partial", res
    assert all("ep_updated" not in p for p in res["points"]), res["points"]


# ── W5 Phase F (#2104): concurrent session_id idempotency ──────────────────


def test_phase_f_deterministic_event_id_converges_two_mints(tmp_path):
    """W5 Phase F (#2104): the sessionCaptured Event id is DETERMINISTIC
    (derived from session_id) — two writers minting the same session's
    capture Event (the #1727 TOCTOU: two concurrent POSTs both observing
    session_existed=False) converge on ONE Event node, never two."""
    import hashlib

    from tortoise.sdk import _session_capture_event_id

    sid = "session_phase_f"
    eid = _session_capture_event_id(sid)
    # Byte-parity format lock: ev_<sha256("sessionCaptured:"+session_id)>
    # truncated to 62 hex chars — the SDK and hosted mint sites share this
    # exact value (a drift would mint two different Event nodes for one
    # session under the concurrent race).
    expected = "ev_" + hashlib.sha256(
        f"sessionCaptured:{sid}".encode()).hexdigest()[:62]
    assert eid == expected, (eid, expected)
    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
    try:
        sdk._create_event(f"session_{sid}", "sessionCaptured", _server_id=eid,
                         startedAt="now", endedAt="now", sessionId=sid,
                         is_episodic=True)
        sdk._create_event(f"session_{sid}", "sessionCaptured", _server_id=eid,
                         startedAt="now", endedAt="now", sessionId=sid,
                         is_episodic=True)
        proj = sdk._get_proj()
        n = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN count(e)",
            params={"eid": eid},
        ).result_set
        assert n[0][0] == 1, f"two mints must converge on ONE Event (got {n[0][0]})"
    finally:
        sdk.close()


def test_phase_f_event_id_is_server_only_channel(tmp_path):
    """W5 Phase F (#2104): the deterministic Event id is a SERVER-ONLY
    channel — an ``id`` arriving via the props passthrough (flat kwarg or
    MCP-style nested props dict) is rejected fail-closed by the
    ``_sanitize_props(reject_id=True)`` backstop, restoring the pre-Phase F
    posture (create_point's #52 pop is the only id-through-props surface).
    The ``_server_id`` keyword (internal capture mints) is the only way in."""
    from tortoise.sdk import _session_capture_event_id

    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
    try:
        sid = "session_server_only"
        eid = _session_capture_event_id(sid)
        # Genuine capture mint still works through the internal channel.
        ev = sdk._create_event(f"session_{sid}", "sessionCaptured",
                              _server_id=eid, is_episodic=True)
        assert ev.get("id") == eid, ev
        # Flat id kwarg — rejected (previously popped + accepted).
        try:
            sdk._create_event("x", "meeting", id="ev_forced")
            raise AssertionError("flat id kwarg must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        # MCP-style nested props id — flattened by _coerce_props, rejected by
        # the backstop (the MCP boundary only inspects top-level keys).
        try:
            sdk._create_event("x", "meeting", props={"id": "ev_forced"})
            raise AssertionError("nested props id must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        # create_entity event branch — same reject.
        try:
            sdk.create_entity("event", "x", eventKind="meeting",
                              id="ev_forced")
            raise AssertionError("create_entity id must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        # The server-only _server_id kwarg must NOT be reachable through the
        # props passthrough — the MCP boundary denylist catches top-level keys;
        # the post-_coerce_props reject catches nested-props flattens (a
        # props={"props": {...}} dict would otherwise splat-bind the
        # keyword-only param).
        try:
            sdk._create_event("x", "meeting",
                             props={"_server_id": "ev_forced"})
            raise AssertionError("nested _server_id props must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        try:
            sdk.create_entity("event", "x", eventKind="meeting",
                              props={"_server_id": "ev_forced"})
            raise AssertionError("nested _server_id props must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        # The EXPLICIT internal param stays the one working channel.
        ev3 = sdk._create_event("x", "meeting", _server_id="ev_internal_ok")
        assert ev3.get("id") == "ev_internal_ok", ev3
        # The ingest-bundle surface (Phase-2 **item splat into create_event)
        # must also reject _server_id at shape time — a tenant entity item
        # would otherwise bind the keyword-only param directly (it never lands
        # in props, so the post-coerce reject cannot see it).
        from tortoise.exceptions import BundleValidationError
        try:
            sdk._ingest({"entities": [{"type": "event", "name": "ing",
                                      "eventKind": "meeting",
                                      "_server_id": "ev_forced_ingest"}]})
            raise AssertionError("ingest _server_id item must be rejected")
        except BundleValidationError as ex:
            assert "_server_id" in str(ex), ex
        n_events = sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev_forced_ingest'}) RETURN count(e)"
        ).result_set[0][0]
        assert n_events == 0, "a rejected ingest must mint nothing"
        # A fresh ULID is still minted when no _server_id is supplied.
        ev2 = sdk._create_event("x", "meeting", is_episodic=False)
        assert ev2.get("id"), ev2
        assert ev2.get("id") != eid, "no _server_id must not reuse a prior id"
        # eventId is server-managed on the ENTITY-update surface (an Event
        # rename desyncs the live node from its EventRecorded journal entry).
        # Point eventId is a WRITABLE provenance property (create_point /
        # update_point authoring path, #1417) — only Event identity is guarded.
        try:
            sdk.update_knowledge(ev2.get("id"), eventId="ev_renamed")
            raise AssertionError("update_entity eventId must be rejected")
        except ValueError as ex:
            assert "server-managed" in str(ex), ex
        # ...while update_point still allows provenance property authoring.
        pt = sdk._create_point("statement", "a point")
        upd = sdk._update_point(pt["id"], eventId="ev_authorable")
        assert sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) RETURN p.eventId",
            params={"i": pt["id"]}).result_set[0][0] == "ev_authorable", upd
        # The _update_entity reject is LABEL-AWARE: a Point target (matched by
        # id) keeps eventId authoring; only Event targets reject.
        sdk.update_knowledge(pt["id"], eventId="ev_authorable_2")
        assert sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) RETURN p.eventId",
            params={"i": pt["id"]}).result_set[0][0] == "ev_authorable_2"
    finally:
        sdk.close()


def test_phase_f_sweep_event_delete_session_guard(tmp_path):
    """W5 Phase F (#2104, review r3): the orphaned-writes sweep's Event delete
    carries a session-absence guard (deterministic eventIds are shared by
    every capture of a session — a concurrent same-session re-capture must not
    lose its Event under the delete-during-capture race). Executes the EXACT
    production Cypher (_SWEEP_EVENT_DELETE_CYPHER) against the real graph in
    both states."""
    from tortoise import hosted_api
    from tortoise.sdk import _session_capture_event_id

    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
    try:
        sid = "session_sweep_guard"
        eid = _session_capture_event_id(sid)
        proj = sdk._get_proj()
        # Stage a Session + its deterministic capture Event (real graph).
        ev = sdk._create_event(f"session_{sid}", "sessionCaptured",
                              _server_id=eid, startedAt="now",
                              endedAt="now", sessionId=sid,
                              is_episodic=True)
        assert ev.get("id") == eid, ev
        proj.g.query("MERGE (s:Session {id:$sid})", params={"sid": sid})
        q = lambda: proj.g.query(  # noqa: E731
            "MATCH (e:Event {eventId:$eid}) RETURN count(e)",
            params={"eid": eid}).result_set[0][0]
        # Live Session present (the concurrent re-capture) → Event survives.
        proj.g.query(hosted_api._SWEEP_EVENT_DELETE_CYPHER,
                     params={"sid": sid, "eid": eid})
        assert q() == 1, "a live Session must protect its deterministic Event"
        # Session absent (true orphan) → Event is deleted.
        proj.g.query("MATCH (s:Session {id:$sid}) DETACH DELETE s",
                     params={"sid": sid})
        proj.g.query(hosted_api._SWEEP_EVENT_DELETE_CYPHER,
                     params={"sid": sid, "eid": eid})
        assert q() == 0, "an absent Session must let the orphaned Event through"
    finally:
        sdk.close()


# ── #2335 WI-1a: stats passthrough into capture meta + resp ────────────────
# The extract_session_v2 telemetry (recovery per-seam tokens, llm, chunks,
# error_census) was eval-lane-only; the product lane dropped it at the meta
# assembly. These tests pin the additive `stats` key on the meta (v2 real /
# replayed+M2 empty) + the resp body, per the #2335 measurement program.

class _TokenFakeLLMResp(_FakeLLMResp):
    """_FakeLLMResp + completion_tokens so the #2408 accumulator records
    per-seam out-tokens (guard: completion_tokens > 0)."""

    def json(self):
        base = super().json()
        base["usage"] = {"completion_tokens": 1234,
                         "prompt_tokens": 500}
        return base


def _install_token_fake_provider(monkeypatch, requests_log):
    """_install_fake_provider + token-bearing usage (S1/S2/S4 all report
    completion_tokens → recovery s2_out_tokens/s4_out_tokens recorded)."""
    import requests as _requests

    def _fake_post(self_or_url, url=None, **kwargs):
        requests_log.append(url)
        system = ((kwargs.get("json") or {}).get("messages") or [{}])[0].get("content", "")
        if "STORY SUMMARIZER" in system:
            content = "The session revealed a new strategy."
        else:
            content = _V2_EMBED_JSON
        return _TokenFakeLLMResp(content)

    monkeypatch.setattr(_requests.Session, "post", _fake_post)


def test_extract_session_v2_meta_carries_stats(sdk, monkeypatch):
    """#2335 WI-1a: the v2 (extracted, meta) contract surfaces the extractor
    stats — meta['stats'] present with the recovery per-seam out-tokens on a
    healthy capture (the #2408 accumulator keys ride through)."""
    from tortoise.model_adapters import _reset_failover_cooldown
    _reset_failover_cooldown()
    requests_log = []
    _install_token_fake_provider(monkeypatch, requests_log)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACT_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    _extracted, meta = sdk._extract_session_v2(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}],
        session_id="s-stats", now="2026-08-20T00:00:00Z")
    assert isinstance(meta.get("stats"), dict), "meta must carry the stats key"
    rec = (meta.get("stats") or {}).get("recovery") or {}
    # healthy v2 run → both seams record (the #2408 accumulator fired)
    assert rec.get("s2_out_tokens", 0) > 0, rec
    assert rec.get("s4_out_tokens", 0) > 0, rec
    assert isinstance(meta.get("stats", {}).get("llm"), dict)


def test_capture_replayed_and_m2_stats_empty(sdk, monkeypatch):
    """#2335 WI-1a: replayed + M2 branches carry stats == {} (no extractor_v2
    telemetry exists there — empty-on-replay/M2 semantics)."""
    # First capture (mock seam → M2 llm path).
    res1 = sdk._capture_session(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}])
    sid = res1["session_id"]
    # Re-capture same id → replayed branch.
    res2 = sdk._capture_session(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}],
        session_id=sid)
    assert res2["extraction_mode"] == "replayed"
    # resp body carries stats on both branches; replayed == {}
    assert "stats" in res1, "resp must carry the stats key"
    assert isinstance(res1["stats"], dict)
    assert res2["stats"] == {}, "replayed has no extractor_v2 telemetry"


def test_capture_resp_carries_stats_v2(sdk, monkeypatch):
    """#2335 WI-1a: the capture receipt (resp) surfaces stats on the v2 path
    (meta.get('stats') rides into the resp body)."""
    from tortoise.model_adapters import _reset_failover_cooldown
    _reset_failover_cooldown()
    requests_log = []
    _install_token_fake_provider(monkeypatch, requests_log)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACT_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    res = sdk._capture_session(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}])
    assert "stats" in res
    assert isinstance(res["stats"], dict)
    rec = (res.get("stats") or {}).get("recovery") or {}
    assert rec.get("s2_out_tokens", 0) > 0, rec


# ── #2335 WI-1d: the observation leg (structured per-capture log line) ────

def test_capture_observation_line_v2(sdk, monkeypatch, caplog):
    """#2335 WI-1d: a healthy v2 capture emits ONE structured observation
    line carrying the size/diagnostic fields (mode/chunks/edus/per-seam max
    out-token) — the diagnosis source when a GO event fires."""
    import logging as _log

    from tortoise.model_adapters import _reset_failover_cooldown
    _reset_failover_cooldown()
    requests_log = []
    _install_token_fake_provider(monkeypatch, requests_log)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACT_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    with caplog.at_level(_log.INFO, logger="tortoise.sdk"):
        sdk._capture_session(
            [{"role": "user", "content": "x"},
             {"role": "assistant", "content": "we decided"}],
            session_id="obs-v2")
    lines = [r.getMessage() for r in caplog.records
             if "capture_observation" in r.getMessage()]
    assert lines, "a v2 capture must emit the observation line"
    import json as _json
    obs = _json.loads(lines[0].split("capture_observation ", 1)[1])
    assert obs["lane"] == "sdk"
    assert obs["mode"].startswith("llm:")
    assert obs["turns"] == 2
    assert obs["chunks"] == 1
    assert obs["edus"] == 2
    # per-seam max out-token present (token-bearing fake → s2_out_tokens)
    assert obs["s2_max_out_tokens"] == 1234, obs
    assert obs["s4_max_out_tokens"] == 1234, obs


def test_capture_observation_line_replayed(sdk, caplog):
    """#2335 WI-1d: a replay emits the observation line with mode=replayed
    and NO fabricated size fields (stats {} on replay — absent-when-no-data)."""
    import logging as _log
    sdk._capture_session(
        [{"role": "user", "content": "x"},
         {"role": "assistant", "content": "we decided"}],
        session_id="obs-replay")
    with caplog.at_level(_log.INFO, logger="tortoise.sdk"):
        sdk._capture_session(
            [{"role": "user", "content": "x"},
             {"role": "assistant", "content": "we decided"}],
            session_id="obs-replay")
    lines = [r.getMessage() for r in caplog.records
             if "capture_observation" in r.getMessage()]
    assert lines
    import json as _json
    obs = _json.loads(lines[0].split("capture_observation ", 1)[1])
    assert obs["mode"] == "replayed"
    assert obs["lane"] == "sdk"
    assert "chunks" not in obs, "a replay has no extractor telemetry"
    assert "edus" not in obs


# #17701: both hosted and eval capture use the real parse ladder and write
# path. Only the model replies are scripted.
_GAP_BASE = "The team decided to ship memory capture first."
_GAP_HEAD = "Release requires a consent check."
_GAP_TAIL = "Support will verify every installation."
_GAP_CONV = [{"role": "user", "content": " ".join((_GAP_BASE, _GAP_HEAD, _GAP_TAIL))}]


def _gap_points(*texts):
    return json.dumps({"points": [
        {"content": text, "pointKind": "statement", "quote": text}
        for text in texts]})


_GAP_CUT = _gap_points(_GAP_HEAD)[:-2] + ', {"content":"Support'
_GAP_FULL = _gap_points(_GAP_HEAD, _GAP_TAIL)
_GAP_UNGROUNDED = _gap_points(_GAP_HEAD, "An invented detail.")


class _CutGapReview:
    model_id = "scripted-gap-review"

    def __init__(self, retry, *, first=_GAP_CUT, length_calls=(), length_reply=_GAP_FULL,
                 partial_s2=False, s2=None):
        self.s2 = s2
        self.first = first
        self.requests = []
        self.retry = retry
        self.length_calls = length_calls
        self.length_reply = length_reply
        self.partial_s2 = partial_s2
        self.caps = []

    def complete(self, *, system, user, max_tokens=None):
        self.last_finish_reason = "stop"
        self.last_completion_tokens = 0
        if "STORY SUMMARIZER" in system:
            return _GAP_CONV[0]["content"]
        if "GAP REVIEWER" in system:
            self.requests.append((system, user))
            self.caps.append(max_tokens)
            self.last_completion_tokens = 20 * len(self.caps)
            if len(self.caps) in self.length_calls:
                self.last_finish_reason = "length"
                return self.length_reply  # even balanced JSON is incomplete on length
            if len(self.caps) == 1:
                return self.first
            reply = (self.retry[len(self.caps) - 2] if isinstance(self.retry, tuple)
                     else self.retry)
            if isinstance(reply, Exception):
                raise reply
            return reply
        if "GRAPH MAPPER" in system:
            base = self.s2 or _gap_points(_GAP_BASE)
            return base[:-2] + ', {"content":"cut' if self.partial_s2 else base
        return "{}"


@pytest.fixture
def gap_model(monkeypatch):
    monkeypatch.setenv("TORTOISE_PARTIAL_GAP_FILL", "1")
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS", raising=False)
    monkeypatch.setattr("tortoise.extractor_v2._COMPLETE_RETRIES", 0)
    return _CutGapReview


def test_hosted_gap_retry_commits_the_complete_review(consent_client, monkeypatch, gap_model):
    from tortoise.embeddings import EmbeddingModel

    # Keep one-time model loading outside the hosted request's wait bound.
    EmbeddingModel.warm_up()
    model = gap_model(_GAP_FULL)
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    monkeypatch.setenv("TORTOISE_EXTRACTOR_MAX_TOKENS", "4096")
    response = consent_client.post(
        "/v1/sessions", json={"conversation": _GAP_CONV, "session_id": "gap-17701"})
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["status"] == "ok", receipt["errors"]
    assert receipt["errors"] == []
    assert receipt["extracted"] == 3
    rows = _graph().g.query(
        "MATCH (s:Session {id:'gap-17701'})-[:CONTAINS]->(p:Point) "
        "WHERE p.id IN $ids RETURN s.capture_ok, p.content",
        {"ids": [p["id"] for p in receipt["points"]]}).result_set
    assert sorted(rows) == sorted([[True, text] for text in (_GAP_BASE, _GAP_HEAD, _GAP_TAIL)])
    assert model.caps == [4096, 4096]
    assert model.requests[0] != model.requests[1]
    stats = receipt["stats"]
    gap = stats["partial_gap_fill"]
    assert gap["partial_retry"] == "recovered"
    assert (gap["llm"]["attempts"], gap["llm"]["retries"]) == (2, 1)
    assert stats["llm"]["completion_tokens"] == 60
    assert stats["recovery"]["s4_out_tokens"] == 40


@pytest.mark.parametrize("retry", [
    _GAP_CUT,
    "{}",
    _gap_points(_GAP_TAIL),
    _GAP_FULL.replace('"statement"', '"decision"', 1),
    _gap_points(_GAP_HEAD),
    _gap_points(_GAP_HEAD, _GAP_HEAD),
    _gap_points(_GAP_HEAD, _GAP_BASE),
    _GAP_UNGROUNDED,
    _GAP_FULL[:-2] + ', {"content":"another cut',
    TimeoutError("gap retry timed out"),
], ids=["cut", "empty", "lost-head", "changed-head", "prefix-only", "duplicate",
        "s2-echo", "ungrounded", "longer-cut", "timeout"])
def test_gap_retry_keeps_partial_visible_to_eval(gap_model, retry):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(retry)
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 2
    assert out["error_census"]["partial_parse"] == 1
    assert any(e.startswith("gap-fill output partial") for e in out["errors"])
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    if isinstance(retry, TimeoutError):
        assert out["error_census"]["transient_timeout"] == 1
        assert len(out["errors"]) == 2
    else:
        assert out["error_census"] == {"partial_parse": 1}
    gap = out["stats"]["partial_gap_fill"]
    assert gap["partial_retry"] == "incomplete"
    if retry == _GAP_UNGROUNDED:
        assert gap["ungrounded_additions"] == 1
    assert gap["llm"]["attempts"] == 2


def _gap_operator(kind="IMPL", src=_GAP_BASE, dst=_GAP_HEAD, **extra):
    op = {"src": src, "dst": dst, "op_type": kind, **extra}
    return json.dumps({**json.loads(_gap_points(_GAP_HEAD)), "operators": [op]})


@pytest.mark.parametrize("retry", [
    _GAP_FULL[:-1] + ', "entities": "garbage"}',
    _GAP_FULL[:-1] + ', "items": [{"content": "unknown"}]}',
    _GAP_FULL[:-1] + ', "type": "another_format"}',
    _gap_points(_GAP_HEAD)[:-1] + ', "entities": [{"name":" ", "kind":"core:thing", "content":"echo"}]}',
    _gap_operator(src=""),
    _gap_operator("BOGUS"),
    _gap_operator(dst=_GAP_BASE.lower()),
    _gap_operator(src="absent"),
    _gap_operator("MITIGATES"),
    _gap_operator("MITIGATES", target_edge={"src": _GAP_BASE, "dst": _GAP_HEAD, "op_type": "NAND"}),
    _gap_operator("MITIGATES", target_edge={"src": _GAP_BASE, "dst": _GAP_BASE}),
    _gap_operator("MITIGATES", target_edge={"src": _GAP_BASE, "dst": "absent"}),
    _gap_operator("MITIGATES", target_edge={"src": _GAP_BASE, "dst": _GAP_HEAD, "op_type": "coherence"}),
    '[' + _GAP_FULL + ', {"points":[{"content":"unfinished',
], ids=["malformed", "unknown", "unknown-format", "blank-identity", "blank-endpoints", "unknown-op",
        "self-link", "absent-claim", "no-target", "nand-target", "self-target",
        "absent-target", "missing-bridge", "torn-envelope"])
def test_gap_retry_rejects_bad_shapes(gap_model, retry):
    from tortoise.extractor_v2 import extract_session_v2

    out = extract_session_v2(gap_model(retry), _GAP_CONV)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_shape_error": 1}
    assert len(out["errors"]) == 2
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})


def test_gap_retry_accepts_an_operator_between_existing_claims(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    out = extract_session_v2(gap_model(_gap_operator()), _GAP_CONV)
    assert out["errors"] == []
    assert out["stats"]["partial_gap_fill"]["added_by_section"] == {"points": 1, "operators": 1}
    assert out["embed_list"]["operators"][0]["dst"] == _GAP_HEAD


_GAP_TURNS = [{"role": "user", "content": _GAP_BASE},
              {"role": "user", "content": _GAP_HEAD + " " + _GAP_TAIL}]


def _gap_edge_retry(gap_model, case):
    kind = "IMPL" if case == "duplicate-impl" else "NAND"
    edge = {"src": _GAP_BASE, "dst": _GAP_HEAD, "op_type": kind}
    review = {"operators": [edge], **json.loads(_gap_points(_GAP_HEAD))}
    cut = json.dumps(review)[:-2] + ', {"content":"cut'
    if case == "duplicate-impl":
        review["operators"].append({**edge, "target_edge": {}})
    elif case in ("duplicate-nand", "direct-impl"):
        review["operators"].append({"src": _GAP_HEAD, "dst": _GAP_BASE,
                                    "op_type": "NAND" if case == "duplicate-nand" else "IMPL"})
    else:
        # S5 reverses the NAND on successive turns. Even on a tie the
        # writer refuses support and attack on the same pair (#12067).
        review["operators"].append({
            **edge, "op_type": "MITIGATES", "strength": 0.3,
            "target_edge": {"src": _GAP_HEAD, "dst": _GAP_BASE, "op_type": "IMPL"}})
    return gap_model(json.dumps(review), first=cut)


_GAP_BUILD = "build #812 passed 214 tests at 14:32:07."


@pytest.fixture(params=["ungrounded-entity", "duplicate-impl", "reversed-nand", "tied-nand", "direct-impl",
                        "minutiae-point", "minutiae-event"])
def ineffective_gap_retry(request, gap_model):
    """A complete prefix followed by a retry that contributes nothing to S5."""
    if request.param.startswith("minutiae-"):
        retry = json.loads(_gap_points(_GAP_HEAD))
        item = {"content": _GAP_BUILD, "quote": _GAP_BUILD}
        if request.param == "minutiae-point":
            retry["points"].append({**item, "pointKind": "statement"})
        else:
            retry["events"] = [{**item, "eventKind": "decision"}]
        return gap_model(json.dumps(retry)), [*_GAP_TURNS, {"role": "user", "content": _GAP_BUILD}]
    if request.param == "ungrounded-entity":
        entity = {"name": "Completely Absent Industries", "kind": "core:organization"}
        retry = {**json.loads(_gap_points(_GAP_HEAD)), "entities": [entity]}
        return gap_model(json.dumps(retry)), _GAP_TURNS
    turns = _GAP_CONV if request.param == "tied-nand" else _GAP_TURNS
    return _gap_edge_retry(gap_model, request.param), turns


def test_gap_retry_recovers_a_torn_envelope_head(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    torn = "[" + _gap_points(_GAP_HEAD) + ', {"content":"cut'
    out = extract_session_v2(gap_model(_GAP_FULL, first=torn), _GAP_CONV)
    assert out["errors"] == []
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_retry_reports_incomplete_when_the_prefix_is_refused(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    point = {"content": _GAP_HEAD, "pointKind": "statement",
             "quote": "a quote absent from the source"}
    cut = json.dumps({"points": [point]})[:-2] + ', {"content":"Support'
    model = gap_model(_GAP_FULL, first=cut)
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 1
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE}


def test_gap_retry_preview_failure_keeps_its_own_error_class(gap_model, monkeypatch):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    def boom(*args, **kwargs):
        raise RuntimeError("graph down")

    monkeypatch.setattr("tortoise.extractor_v2._gap_entity_admitted", boom)
    entity = {"name": "the ticket fix", "kind": "unclassified"}
    retry = {**json.loads(_gap_points(_GAP_HEAD)), "entities": [entity]}
    turns = [*_GAP_TURNS, {"role": "user", "content": "We discussed the ticket fix."}]
    out = extract_session_v2(gap_model(json.dumps(retry)), turns,
                             kind_classifier=_stub_classifier())
    gap = out["stats"]["partial_gap_fill"]
    assert gap["partial_retry"] == "incomplete"
    assert "sourcing_check_error" not in gap
    assert out["error_census"] == {"partial_parse": 1, "transient_unknown": 1}
    assert any("gap-fill failed: transient_unknown" in e for e in out["errors"])


def test_gap_retry_follows_a_transient_head_retry(gap_model, monkeypatch):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setattr("tortoise.extractor_v2._COMPLETE_RETRIES", 1)
    monkeypatch.setattr("tortoise.extractor_v2._BACKOFF_BASE_S", 0.0)

    class FlakyHead(gap_model):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.raised = False

        def complete(self, *, system, user, max_tokens=None):
            if "GAP REVIEWER" in system and not self.raised:
                self.raised = True
                raise TimeoutError("transient head blip")
            return super().complete(system=system, user=user, max_tokens=max_tokens)

    out = extract_session_v2(FlakyHead(_GAP_FULL), _GAP_CONV)
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_retry_rejects_an_entity_route_mentions_holds(gap_model, monkeypatch):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_REFERENTIALITY", "1")
    point = {**json.loads(_gap_points(_GAP_HEAD))["points"][0],
             "about_entities": ["it"]}
    cut = '{"points": [' + json.dumps(point) + ', {"content":"Support'
    retry = {"points": [point], "entities": [{"name": "it", "kind": "core:plan"}]}
    out = extract_session_v2(gap_model(json.dumps(retry), first=cut), _GAP_CONV)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert not out["embed_list"].get("entities")


@pytest.mark.parametrize("wrapped", [
    f"Here is the completed review:\n```json\n{_GAP_FULL}\n```\nLet me know.",
    f"Here is the review [final]:\n{_GAP_FULL}\nLet me know if you need {{more}}.",
])
def test_gap_retry_accepts_a_prose_wrapped_completion(gap_model, wrapped):
    from tortoise.extractor_v2 import extract_session_v2

    out = extract_session_v2(gap_model(wrapped), _GAP_CONV)
    assert out["error_census"] == {}
    assert out["errors"] == []
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_retry_accepts_a_balanced_array_wrapped_review(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    complete = gap_model(_GAP_FULL, first=f"[{_GAP_FULL}]")
    out = extract_session_v2(complete, _GAP_CONV)
    assert len(complete.caps) == 1
    assert out["error_census"] == {}
    assert out["errors"] == []
    assert "partial_retry" not in out["stats"]["partial_gap_fill"]
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}

    recovered = gap_model(f"[{_GAP_FULL}]")
    out = extract_session_v2(recovered, _GAP_CONV)
    assert len(recovered.caps) == 2
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_review_without_source_skips_the_correction_call(gap_model):
    from tortoise.extractor_v2 import run_partial_gap_fill

    model = gap_model(_GAP_FULL)
    stats = {}
    out = run_partial_gap_fill(
        model, "story", {"points": [{"content": "x"}]},
        stats=stats, edus=None, review_generalisation=True)
    assert len(model.requests) == 1
    assert stats["partial_retry"] == "incomplete"
    assert stats["partial"] is True
    assert [p["content"] for p in out["points"]] == [_GAP_HEAD]


def test_gap_stripped_names_uses_one_normalisation(monkeypatch):
    from tortoise import admission
    from tortoise.extractor_v2 import _gap_stripped_names

    monkeypatch.setattr(admission, "admission_test", lambda batch, **kw: {
        "admitted": [{"name": " Acme"}],
        "demoted": [{"name": " Acme", "verdict": "demoted"}],
    })
    held = _gap_stripped_names(
        {"entities": [{"name": " Acme"}]},
        {"admitted_points": [], "admitted_events": []}, None, set())
    assert held == set()


def test_gap_retry_ignores_a_junk_key_in_the_partial_prefix(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    point = json.dumps(json.loads(_gap_points(_GAP_HEAD))["points"][0])
    cut = ('{"note": "model commentary", "points": [' + point
           + ', {"content":"Support')
    model = gap_model(_GAP_FULL, first=cut)
    out = extract_session_v2(model, _GAP_CONV)
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_retry_treats_a_repaired_head_as_complete(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(_GAP_FULL, first=_gap_points(_GAP_HEAD)[:-1])
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 1
    assert out["error_census"] == {}
    assert out["errors"] == []
    assert "partial_retry" not in out["stats"]["partial_gap_fill"]
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD}


def test_gap_retry_accepts_a_repaired_completion(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(_GAP_FULL[:-1])
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 2
    assert out["error_census"] == {}
    assert out["errors"] == []
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


def test_gap_retry_recovers_a_torn_tail_after_a_repaired_head(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    extra = "Consent must be recorded before the session starts."
    conv = [{"role": "user", "content": " ".join((
        _GAP_BASE, _GAP_HEAD, extra, _GAP_TAIL))}]

    def row(text):
        return {"content": text, "pointKind": "statement", "quote": text}

    first = ('{"points": [' + json.dumps(row(_GAP_HEAD)) + json.dumps(row(extra))
             + ']}, {"points": [' + json.dumps(row(_GAP_TAIL)))
    model = gap_model(_gap_points(_GAP_HEAD, extra, _GAP_TAIL), first=first)
    out = extract_session_v2(model, conv)
    assert len(model.caps) == 2
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, extra, _GAP_TAIL}


def test_gap_retry_resolves_a_write_span_operator_endpoint(gap_model):
    from tortoise.extractor_v2 import _write_span, extract_session_v2

    detail = ("Only when the agent remembers the consent boundary can support "
              * 25).strip()
    conv = [{"role": "user", "content": " ".join((
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL, detail))}]
    review = {"points": [
        {"content": _GAP_HEAD, "pointKind": "statement", "quote": _GAP_HEAD},
        {"content": _GAP_TAIL, "pointKind": "statement", "quote": _GAP_TAIL},
        {"content": detail, "pointKind": "statement", "quote": detail}],
        "operators": [{"src": _write_span(detail, 1000), "dst": _GAP_HEAD,
                       "op_type": "IMPL"}]}
    out = extract_session_v2(gap_model(json.dumps(review)), conv)
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert len(out["embed_list"]["operators"]) == 1


def test_gap_retry_does_not_rejudge_a_prefix_operator(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    head = json.loads(_gap_points(_GAP_HEAD))
    head["operators"] = [{"src": _GAP_HEAD, "dst": _GAP_HEAD, "op_type": "IMPL"}]
    cut = json.dumps(head)[:-2] + ', {"content":"Support'
    retry = {**json.loads(_GAP_FULL), "operators": head["operators"]}
    out = extract_session_v2(
        gap_model(json.dumps(retry), first=cut), _GAP_CONV)
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


@pytest.mark.parametrize("extra", [
    {"relations": [{"src": "Nobody Inc", "dst": "Nobody Else",
                    "predicate": "bogus"}]},
    {"relations": [{"garbage": 1}]},
    {"retractions": [{"content": _GAP_TAIL}]},
    {"chain_notes": [{"chain": "", "finding": "", "action": ""}]},
    {"link_before_create": [{"searched_for": "x", "found": True}]},
    {"mentions": [{"surface": "it", "claim_ref": "absent claim"}]},
], ids=["relation", "malformed-relation", "retraction", "chain-note", "inert-lbc",
        "unresolved-mention"])
def test_gap_retry_needs_an_effective_claim_addition(gap_model, extra):
    """An S5-droppable channel alone cannot prove the truncated tail returned."""
    from tortoise.extractor_v2 import extract_session_v2

    review = {**json.loads(_gap_points(_GAP_HEAD)), **extra}
    out = extract_session_v2(gap_model(json.dumps(review)), _GAP_CONV)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"]["partial_parse"] == 1
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}


@pytest.mark.parametrize("classify_later", [False, True])
def test_gap_retry_filters_an_absent_entity_on_a_valid_recovery(gap_model, monkeypatch, classify_later):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    if classify_later:
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    retry = json.loads(_gap_points(_GAP_HEAD, _GAP_TAIL))
    retry["entities"] = [{"name": "Ghost Absent Company", "kind": "unclassified"}]
    kwargs = {"kind_classifier": _stub_classifier()} if classify_later else {}
    out = extract_session_v2(gap_model(json.dumps(retry)), _GAP_CONV, **kwargs)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}
    assert all(e.get("name") != "Ghost Absent Company"
               for e in out["embed_list"].get("entities") or [])
    assert all(e.get("name") != "Ghost Absent Company"
               for e in (out.get("payload") or {}).get("entities") or [])


@pytest.mark.parametrize("classify_later", [False, True])
def test_gap_retry_keeps_a_grounded_entity_beside_an_absent_one(
        gap_model, monkeypatch, classify_later):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    if classify_later:
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    name = "Northwind Industries"
    turns = [*_GAP_TURNS, {"role": "user", "content": f"We discussed {name}."}]
    retry = json.loads(_gap_points(_GAP_HEAD))
    retry["entities"] = [
        {"name": name, "kind": "core:organization"},
        {"name": "Ghost Absent Company", "kind": "unclassified"},
    ]
    kwargs = {"kind_classifier": _stub_classifier()} if classify_later else {}
    out = extract_session_v2(gap_model(json.dumps(retry)), turns, **kwargs)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert [e["name"] for e in out["embed_list"]["entities"]] == [name]


@pytest.mark.parametrize("reply", [
    _GAP_FULL + '\n[{"content":"Support will verify every installation.',
    _GAP_FULL + '\n```json\n{"content":"Support will verify every installation.',
    _GAP_FULL + '\n"unfinished JSON string',
    f"[invalid {_GAP_FULL}]",
    f"[\n```json\n{_GAP_FULL}\n```",
    '{"review":\n```json\n' + _GAP_FULL + '\n```',
    _gap_points(_GAP_HEAD) + f"\n```json\n{_GAP_FULL}\n```",
    f'"invalid {_GAP_FULL}',
    f"[{_GAP_FULL}\u00a0]",
    _GAP_FULL + '\nAdditional findings:\n{"points":[{"content":"Torn',
    _GAP_FULL + '\nAdditional findings: {"points":[{"content":"Torn',
    _GAP_FULL + '\nSecond review: {}',
    _GAP_FULL + '\nSecond review: [null,',
    _GAP_FULL + '\nSecond review: [',
    _GAP_FULL + '\nSecond review: [tru',
    _GAP_FULL + '\nSecond review: "unfinished JSON string',
    _GAP_FULL + '\nSummary follows [null,',
    f"```json\n{_GAP_FULL}\n```" + '\nAdditional findings:\n{"points":[{"content":"Torn',
], ids=["array-continuation", "second-fence", "quoted-tail", "invalid-array-prefix",
        "fenced-torn-array", "fenced-torn-object", "competing-review", "quoted-prefix",
        "invalid-array-whitespace", "labelled-tail", "inline-labelled-tail", "second-empty-object",
        "second-torn-array-with-member", "second-torn-array-without-member",
        "second-torn-literal", "second-torn-string", "unpunctuated-label",
        "labelled-tail-after-fence"])
def test_gap_retry_rejects_an_incomplete_envelope_around_a_complete_review(gap_model, reply):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(reply)
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 2
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"].get("partial_parse") == 1
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})


@pytest.mark.parametrize("continuation", [
    '\n[{"content":"Support will verify every installation.',
    '\n```json\n{"content":"Support will verify every installation.',
], ids=["array-continuation", "second-fence"])
def test_gap_retry_retries_a_head_with_a_complete_object_and_torn_continuation(
        gap_model, continuation):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(_GAP_FULL, first=_gap_points(_GAP_HEAD) + continuation)
    out = extract_session_v2(model, _GAP_CONV)
    assert len(model.caps) == 2
    assert out["error_census"] == {}
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}


@pytest.mark.parametrize("classify_later", [False, True])
def test_gap_retry_pruned_conflict_cannot_veto_a_valid_addition(
        gap_model, monkeypatch, classify_later):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    if classify_later:
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    left, right = _GAP_HEAD, _GAP_TAIL
    retry = json.loads(_gap_points(left, right))
    retry["operators"] = [
        {"src": left, "dst": right, "op_type": "IMPL"},
        {"src": left, "dst": right, "op_type": "NAND",
         "target_edge": {"src": "Ghost Absent Corp", "dst": right}},
    ]
    retry["entities"] = [{"name": "Ghost Absent Corp", "kind": "unclassified"}]
    first = _gap_points(left)[:-2] + ', {"content":"Support'
    kwargs = {"kind_classifier": _stub_classifier()} if classify_later else {}
    out = extract_session_v2(gap_model(json.dumps(retry), first=first), _GAP_CONV, **kwargs)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]


def test_gap_retry_pruned_mitigation_cannot_veto_a_valid_addition(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    retry = json.loads(_gap_points(_GAP_HEAD, _GAP_TAIL))
    retry["operators"] = [{
        "src": _GAP_BASE, "dst": "Ghost Absent Corp", "op_type": "MITIGATES",
        "target_edge": {"src": _GAP_BASE, "dst": _GAP_HEAD, "op_type": "coherence"},
    }]
    retry["entities"] = [{"name": "Ghost Absent Corp", "kind": "unclassified"}]
    out = extract_session_v2(gap_model(json.dumps(retry)), _GAP_CONV)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert {p["content"] for p in out["embed_list"]["points"]} == {
        _GAP_BASE, _GAP_HEAD, _GAP_TAIL}
    assert not out["payload"]["operators"]


def test_gap_retry_strips_absent_references_from_s2_without_classify_later(gap_model):
    from tortoise.commit_schema import validate_payload_dict
    from tortoise.extractor_v2 import extract_session_v2

    base = json.loads(_gap_points(_GAP_BASE))
    base["points"][0]["about_entities"] = ["the launch plan"]
    retry = json.loads(_gap_points(_GAP_HEAD, _GAP_TAIL))
    retry["entities"] = [{"name": "the launch plan", "kind": "unclassified"}]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), _GAP_CONV)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert all(e.get("name") != "the launch plan"
               for e in out["embed_list"].get("entities") or [])
    result, _ = validate_payload_dict(out["payload"])
    assert result.ok, result.errors
    assert all("the launch plan" not in (p.get("about_entities") or [])
               for p in out["payload"].get("points") or [])


def test_gap_retry_accepts_a_grounded_entity(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    entity = {"name": "Northwind Industries", "kind": "core:organization"}
    retry = {**json.loads(_gap_points(_GAP_HEAD)), "entities": [entity]}
    turns = [*_GAP_TURNS, {"role": "user", "content": "Northwind Industries owns the release."}]
    out = extract_session_v2(gap_model(json.dumps(retry)), turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert [e["name"] for e in out["embed_list"]["entities"]] == [entity["name"]]


def test_hosted_gap_retry_refused_entity_restores_original_union(consent_client, monkeypatch, gap_model):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel.warm_up()
    monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    monkeypatch.setattr("tortoise.extractor_v2._default_kind_classifier", lambda *a, **kw: _stub_classifier())
    name = "Northwind Industries"
    turns = [*_GAP_TURNS, {"role": "user", "content": f"We discussed {name}."}]
    retry = json.loads(_gap_points(_GAP_HEAD, _GAP_BASE))
    retry["points"][1]["quote"] = _GAP_TAIL
    retry["entities"] = [{"name": name, "kind": "unclassified"}]
    model = gap_model(json.dumps(retry))
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    response = consent_client.post(
        "/v1/sessions", json={"conversation": turns, "session_id": "gap-deferred"})
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert len(model.caps) == 2
    assert receipt["status"] == "partial"
    graph = _graph().g
    points = graph.query(
        "MATCH (s:Session {id:'gap-deferred'})-[:CONTAINS]->(p:Point) "
        "WHERE p.id IN $ids RETURN s.capture_ok, p.content, p.source_turn_id",
        {"ids": [p["id"] for p in receipt["points"]]}).result_set
    entities = graph.query("MATCH (e {name:$name}) RETURN e.name", {"name": name}).result_set
    assert (entities, sorted(points)) == ([], sorted([[False, _GAP_BASE, 0], [False, _GAP_HEAD, 1]]))
    gap = receipt["stats"]["partial_gap_fill"]
    assert gap["partial_retry"] == "incomplete"
    assert gap["added_by_section"] == {"points": 1}
    assert gap["grounded_additions"] == 1
    assert "replaced_items" not in gap
    assert receipt["stats"]["s4_merge"]["s4_items"] == 1


def test_gap_retry_refusal_keeps_original_classifications(gap_model, monkeypatch):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    s2 = {"entities": [{"name": "the launch plan", "kind": "unclassified"}],
          **json.loads(_gap_points(_GAP_BASE))}
    prefix = {"entities": [{"name": "the deployment workflow", "kind": "unclassified"}],
              **json.loads(_gap_points(_GAP_HEAD))}
    first = json.dumps(prefix)[:-2] + ', {"content":"cut'
    prefix["entities"].extend([{"name": "the launch PLAN", "kind": "unclassified"},
                               {"name": "Northwind Industries", "kind": "unclassified"}])
    turns = [*_GAP_TURNS, {"role": "user", "content": "Northwind Industries owns the launch plan and the deployment workflow."}]
    classifier = _stub_classifier()
    classify = classifier.classify_items

    def observe(items):
        return classify([{**i, "text": i["text"].replace("PLAN", "workflow")} for i in items])

    monkeypatch.setattr(classifier, "classify_items", observe)
    model = gap_model(json.dumps(prefix), first=first, s2=json.dumps(s2))
    out = extract_session_v2(model, turns, kind_classifier=classifier)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert [(e["name"], e["kind"]) for e in out["embed_list"]["entities"]] == [
        ("the launch plan", "core:plan"), ("the deployment workflow", "core:workflow")]


@pytest.mark.parametrize(("corrected_kind", "noun"), [
    ("decision", "occurrence"), ("decision", "instance"), ("unclassified", "occurrence")])
def test_gap_retry_classifies_only_the_selected_event(gap_model, corrected_kind, noun, monkeypatch):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise import extractor_v2

    text = f"We decided to register every {noun} of this failure."
    event = {"content": text, "quote": text}
    original = "unclassified" if corrected_kind == "decision" else "decision"
    s2 = {"events": [{**event, "eventKind": original}]}
    retry = {**json.loads(_gap_points(_GAP_HEAD)),
             "events": [{**event, "eventKind": corrected_kind}],
             "entities": [{"name": "the ticket fix", "kind": "unclassified"}]}
    turns = [{"role": "user", "content": text},
             {"role": "user", "content": _GAP_HEAD + " We discussed the ticket fix."}]
    model = gap_model(json.dumps(retry), s2=json.dumps(s2))
    kinds = []
    search = extractor_v2.search_graph

    def observe(sdk, batch, story, **kwargs):
        kinds.append(batch["events"][0]["eventKind"])
        return search(sdk, batch, story, **kwargs)

    monkeypatch.setattr(extractor_v2, "search_graph", observe)
    out = extractor_v2.extract_session_v2(model, turns, kind_classifier=_stub_classifier())
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    expected = "decision" if corrected_kind == "decision" else "occurrence"
    assert kinds == ["decision" if corrected_kind == "decision" else "core:occurrence"]
    assert out["payload"]["events"][0]["eventKind"] == expected


def test_gap_retry_preserves_equal_json_numbers(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    first = _GAP_CUT.replace('{"content":', '{"confidence":1,"content":', 1)
    retry = _GAP_FULL.replace('{"content":', '{"confidence":1.0,"content":', 1)
    out = extract_session_v2(gap_model(retry, first=first), _GAP_TURNS)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"


def test_gap_retry_accepts_telemetry_linked_to_an_existing_decision(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    s2 = {"events": [{"content": _GAP_BASE, "quote": _GAP_BASE, "eventKind": "decision",
                      "about_entities": ["memory capture"]}]}
    retry = json.loads(_gap_points(_GAP_HEAD, _GAP_BUILD))
    retry["points"][1]["about_entities"] = ["memory capture"]
    turns = [*_GAP_TURNS, {"role": "user", "content": _GAP_BUILD}]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(s2)), turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert _GAP_BUILD in [p["content"] for p in out["embed_list"]["points"]]


@pytest.mark.parametrize("kind", ["IMPL", "MITIGATES"])
def test_gap_retry_cannot_credit_an_edge_pruned_with_minutiae(gap_model, kind):
    from tortoise.extractor_v2 import extract_session_v2

    left, right = "Our p95 SLO is 20 ms.", "Our p99 SLO is 80 ms."
    second = "build #813 passed 212 tests at 14:33:08."
    retry = json.loads(_gap_points(right, _GAP_BUILD))
    if kind == "IMPL":
        retry["points"].extend(json.loads(_gap_points(second))["points"])
        retry["operators"] = [{"src": _GAP_BUILD, "dst": second, "op_type": kind}]
    else:
        # The outer destination is pruned before S5 can imply the target.
        retry["operators"] = [{"src": left, "dst": _GAP_BUILD, "op_type": kind,
                               "target_edge": {"src": left, "dst": right}}]
    turns = [{"role": "user", "content": text} for text in (left, right, _GAP_BUILD, second)]
    model = gap_model(json.dumps(retry), first=_gap_points(right)[:-2] + ', {"content":"cut',
                      s2=_gap_points(left))
    out = extract_session_v2(model, turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}


@pytest.mark.parametrize("echo", ["first", "both", "correction"])
def test_gap_retry_json_mode_echo(gap_model, echo):
    from tortoise.extractor_v2 import extract_session_v2

    def echoed(raw):
        return '{"type":"json_object",' + raw[1:]

    model = gap_model(_GAP_FULL if echo == "first" else echoed(_GAP_FULL),
                      first=_GAP_CUT if echo == "correction" else echoed(_GAP_CUT))
    out = extract_session_v2(model, _GAP_TURNS)
    assert len(model.caps) == 2
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert [p["content"] for p in out["embed_list"]["points"]] == [_GAP_BASE, _GAP_HEAD, _GAP_TAIL]


def test_gap_retry_rejects_boolean_in_place_of_turn_number(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    first = _GAP_CUT.replace('{"content":', '{"source_turn_id":1,"content":', 1)
    retry = _GAP_FULL.replace('{"content":', '{"source_turn_id":true,"content":', 1)
    out = extract_session_v2(gap_model(retry, first=first), _GAP_TURNS)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    base, prefix = out["embed_list"]["points"]
    assert base["content"] == _GAP_BASE and prefix["content"] == _GAP_HEAD
    assert type(prefix["source_turn_id"]) is int and prefix["source_turn_id"] == 1


@pytest.mark.parametrize("duplicate", ["quote", "boolean", "unchanged"])
def test_hosted_gap_retry_preserves_merged_prefix_winner(consent_client, monkeypatch, gap_model, duplicate):
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel.warm_up()
    review = json.loads(_GAP_FULL)
    prefix, tail = review["points"]
    prefix["source_turn_id"] = 1
    first = json.dumps({"points": [prefix]})[:-2] + ', {"content":"cut'
    echo = dict(prefix)
    if duplicate == "quote":
        echo["quote"] = _GAP_BASE
    if duplicate == "boolean":
        echo["source_turn_id"] = True
    review["points"].append(echo)
    model = gap_model(json.dumps(review), first=first, s2=_gap_points(_GAP_BASE, _GAP_HEAD))
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    response = consent_client.post(
        "/v1/sessions", json={"conversation": _GAP_TURNS, "session_id": "gap-winner"})
    assert response.status_code == 200, response.text
    receipt = response.json()
    recovered = duplicate == "unchanged"
    assert receipt["status"] == ("ok" if recovered else "partial")
    assert receipt["stats"].get("recovery", {}).get("s4_out_tokens") == (40 if recovered else None)
    rows = _graph().g.query(
        "MATCH (s:Session {id:'gap-winner'})-[:CONTAINS]->(p:Point) "
        "WHERE p.id IN $ids RETURN s.capture_ok, p.content, p.source_turn_id",
        {"ids": [p["id"] for p in receipt["points"]]}).result_set
    expected = [[recovered, _GAP_BASE, 0], [recovered, _GAP_HEAD, 1]]
    if recovered:
        expected.append([True, tail["content"], 1])
    assert sorted(rows) == sorted(expected)


_GAP_LONG = "The release agreement requires " + "ongoing verification of " * 42


@pytest.mark.parametrize("existing", ["s2", "prefix"])
def test_hosted_gap_retry_suffix_fold_is_not_recovery(consent_client, monkeypatch, gap_model, existing):
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel.warm_up()
    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    base, head = (uk, _GAP_HEAD) if existing == "s2" else (_GAP_BASE, uk)
    turns = [{"role": "user", "content": text} for text in (base, head, us)]
    model = gap_model(_gap_points(head, us), first=_gap_points(head)[:-2] + ', {"content":"cut',
                      s2=_gap_points(base))
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    response = consent_client.post(
        "/v1/sessions", json={"conversation": turns, "session_id": "gap-fold"})
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["status"] == "partial"
    assert receipt["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert "s4_out_tokens" not in receipt["stats"].get("recovery", {})
    rows = _graph().g.query(
        "MATCH (s:Session {id:'gap-fold'})-[:CONTAINS]->(p:Point) "
        "WHERE p.id IN $ids RETURN s.capture_ok, p.content",
        {"ids": [p["id"] for p in receipt["points"]]}).result_set
    assert sorted(rows) == sorted([[False, text[:1000].strip()] for text in (base, head)])


@pytest.mark.parametrize("case", ["demoted", "self", "duplicate", "new-edge"])
def test_gap_retry_suffix_fold_uses_admitted_points_and_edges(gap_model, case):
    from tortoise.extractor_v2 import extract_session_v2

    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    turns = [{"role": "user", "content": text} for text in (uk, _GAP_HEAD, us)]
    base = json.loads(_gap_points(uk))
    retry = json.loads(_gap_points(_GAP_HEAD, us))
    if case == "demoted":
        base["points"][0]["quote"] = "Completely different source quote with several unrelated words."
    else:
        if case == "duplicate":
            base["operators"] = [{"src": uk, "dst": _GAP_HEAD, "op_type": "IMPL"}]
        retry["operators"] = [{"src": us, "dst": uk if case == "self" else _GAP_HEAD,
                               "op_type": "IMPL"}]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), turns)
    recovered = case in ("demoted", "new-edge")
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == ("recovered" if recovered else "incomplete")
    expected = {} if recovered else {"partial_parse": 1}
    if case == "self":
        expected["gap_fill_shape_error"] = 1
    assert out["error_census"] == expected
    assert sorted(p["source_turn_id"] for p in out["payload"]["points"]) == (
        [1, 2] if case == "demoted" else [0, 1])
    assert len(out["payload"]["operators"]) == int(case in ("duplicate", "new-edge"))


@pytest.mark.parametrize("addition", ["retraction", "edge", "retry-edge"])
def test_gap_retry_suffix_fold_keeps_independent_additions(gap_model, addition):
    from tortoise.extractor_v2 import extract_session_v2

    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    turns = [{"role": "user", "content": text} for text in (uk, _GAP_HEAD, us, _GAP_TAIL)]
    if addition == "retraction":
        base = _gap_points(uk)
        retry = {**json.loads(_gap_points(_GAP_HEAD, us)), "retractions": [{"content": _GAP_TAIL}]}
    else:
        s2 = json.loads(_gap_points(uk, us))
        s2["points"][0]["quote"] = "An unrelated quote absent from the source."
        retry = json.loads(_gap_operator(src=us))
        if addition == "edge":
            s2["operators"] = [{"src": uk, "dst": _GAP_HEAD, "op_type": "IMPL"}]
        else:
            retry["operators"].append({"src": uk, "dst": _GAP_HEAD, "op_type": "NAND"})
        base = json.dumps(s2)
    out = extract_session_v2(gap_model(json.dumps(retry), s2=base), turns)
    if addition == "retraction":
        assert out["error_census"] == {"partial_parse": 1}
        assert not out["embed_list"].get("retractions")
        return
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "recovered"
    assert out["error_census"] == {}
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]


@pytest.mark.parametrize("case", ["echo-only", "echo-and-edge", "folded-mitigation"])
def test_gap_retry_credits_only_a_new_edge_after_suffix_fold(gap_model, case):
    from tortoise.extractor_v2 import extract_session_v2

    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    turns = [{"role": "user", "content": text} for text in (uk, _GAP_HEAD, us)]
    base = json.loads(_gap_points(uk, us))
    target = {"src": uk, "dst": _GAP_HEAD}
    retry = json.loads(_gap_operator(src=us))
    if case == "folded-mitigation":
        # S5 drops the self-loop before it can imply an IMPL.
        base["operators"] = [{"src": uk, "dst": us, "op_type": "MITIGATES", "target": target}]
    else:
        base["points"][0]["quote"] = "An unrelated quote absent from the source."
        base["operators"] = [{**target, "op_type": "IMPL"}]
        retry["points"].append(json.loads(_gap_points(uk))["points"][0])
        if case == "echo-only":
            del retry["operators"]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), turns)
    claims = {p["id"]: p["content"] for p in out["payload"]["points"]}
    edges = {(claims[op["src"]], claims[op["dst"]], op["op_type"]) for op in out["payload"]["operators"]}
    expected = ({"partial_parse": 1}, set()) if case == "echo-only" else (
        {}, {(us[:1000].strip(), _GAP_HEAD, "IMPL")})
    assert (out["error_census"], edges) == expected


@pytest.mark.parametrize("endpoint", ["point", "event", "absent"])
def test_gap_retry_suffix_fold_resolves_refused_reference(gap_model, monkeypatch, endpoint):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "1")
    shared = "The cache TTL is 20 minutes for " + "ongoing verification of " * 42
    uk, us = shared + "the UK rollout.", shared + "the US rollout."
    quote = "The cache TTL is 20 hours"
    turns = [{"role": "user", "content": text} for text in (quote, _GAP_HEAD, us, uk)]
    base = json.loads(_gap_points(uk, us) if endpoint == "point" else _gap_points(uk))
    base["points"][0]["quote"] = quote
    if endpoint == "event":
        base["events"] = [{"content": uk, "quote": uk, "eventKind": "decision"}]
    out = extract_session_v2(gap_model(_gap_operator(src=uk), s2=json.dumps(base)), turns)
    if endpoint == "absent":
        assert out["error_census"] == {"partial_parse": 1}
        assert not out["payload"]["operators"]
    else:
        assert out["error_census"] == {}
        assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]


@pytest.mark.parametrize("enforced", [True, False])
def test_gap_retry_suffix_fold_skips_refused_value(gap_model, monkeypatch, enforced):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "1" if enforced else "0")
    shared = "The cache TTL is 20 minutes for " + "ongoing verification of " * 42
    uk, us = shared + "the UK rollout.", shared + "the US rollout."
    quote = "The cache TTL is 20 hours"
    turns = [{"role": "user", "content": text} for text in (quote, _GAP_HEAD, us)]
    base = json.loads(_gap_points(uk))
    base["points"][0]["quote"] = quote
    model = gap_model(_gap_points(_GAP_HEAD, us), s2=json.dumps(base))
    out = extract_session_v2(model, turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == ("recovered" if enforced else "incomplete")
    assert out["error_census"] == ({} if enforced else {"partial_parse": 1})
    assert sorted(p["source_turn_id"] for p in out["payload"]["points"]) == ([1, 2] if enforced else [0, 1])


def test_gap_retry_pruning_cannot_erase_a_previously_admitted_edge(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    left, right = "Our p95 SLO is 20 ms.", "Our p99 SLO is 80 ms."
    turns = [{"role": "user", "content": text} for text in (left, right, _GAP_BUILD)]
    edge = {"src": left, "dst": right, "op_type": "IMPL"}
    base = json.loads(_gap_points(left))
    base["operators"] = [{**edge, "target_edge": {"src": _GAP_BUILD, "dst": right}}]
    retry = json.loads(_gap_points(right, _GAP_BUILD))
    retry["operators"] = [edge]
    model = gap_model(json.dumps(retry), first=_gap_points(right)[:-2] + ', {"content":"cut',
                      s2=json.dumps(base))
    out = extract_session_v2(model, turns)
    assert out["error_census"] == {"partial_parse": 1}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]
    assert [p["content"] for p in out["embed_list"]["points"]] == [left, right]


@pytest.mark.parametrize("pruned", [True, False])
def test_gap_retry_mitigation_requires_a_surviving_bridge(gap_model, pruned):
    from tortoise.extractor_v2 import extract_session_v2

    left, right = "Our p95 SLO is 20 ms.", "Our p99 SLO is 80 ms."
    turns = [{"role": "user", "content": text} for text in (left, right, _GAP_BUILD)]
    edge = {"src": left, "dst": right, "op_type": "coherence"}
    base = json.loads(_gap_points(left))
    base["operators"] = [
        {**edge, "target_edge": {"src": _GAP_BUILD, "dst": right}},
        {"src": right, "dst": right, "op_type": "MITIGATES", "target": edge},
    ]
    retry = json.loads(_gap_points(right, _GAP_BUILD) if pruned else _gap_points(right))
    retry["operators"] = [{"src": right, "dst": left, "op_type": "MITIGATES", "target": edge}]
    model = gap_model(json.dumps(retry), first=_gap_points(right)[:-2] + ', {"content":"cut',
                      s2=json.dumps(base))
    out = extract_session_v2(model, turns)
    assert out["error_census"] == ({"partial_parse": 1, "gap_fill_shape_error": 1} if pruned else {})
    assert [op["op_type"] for op in out["payload"]["operators"]] == (
        ["coherence"] if pruned else ["coherence", "MITIGATES"])


@pytest.mark.parametrize("classification", ["explicit", "core", "pack", "grounded"])
def test_gap_retry_cannot_credit_an_edge_pruned_with_an_entity(gap_model, classification):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    name = "the ticket fix" if classification == "pack" else "the launch plan"
    kind = "core:plan" if classification == "explicit" else "unclassified"
    turns = [*_GAP_TURNS, {"role": "user", "content": _GAP_BUILD}]
    if classification == "grounded":
        turns.append({"role": "user", "content": "We discussed the launch plan."})
    base = json.loads(_gap_points(_GAP_BASE, _GAP_BUILD))
    base["points"][1]["quote"] = "An unrelated quote absent from the source."
    base["entities"] = [{"name": name, "kind": kind}]
    base["operators"] = json.loads(_gap_operator(
        target_edge={"src": _GAP_BUILD, "dst": _GAP_HEAD}))["operators"]
    retry = _gap_operator(target_edge={"src": name, "dst": _GAP_HEAD})
    classifier = None if classification == "explicit" else _stub_classifier()
    out = extract_session_v2(gap_model(retry, s2=json.dumps(base)), turns, kind_classifier=classifier)
    recovered = classification == "grounded"
    assert out["error_census"] == ({} if recovered else {"partial_parse": 1})
    assert out["stats"]["recovery"].get("s4_out_tokens") == (40 if recovered else None)
    assert [op["op_type"] for op in out["payload"]["operators"]] == (["IMPL"] if recovered else [])


@pytest.mark.parametrize("route", [True, False])
def test_gap_retry_respects_carried_mention_holds(gap_model, monkeypatch, route):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_REFERENTIALITY", "1" if route else "0")
    turns = [*_GAP_TURNS, {"role": "user", "content": "We discussed it today."},
             {"role": "user", "content": _GAP_BUILD}]
    base = json.loads(_gap_points(_GAP_BASE, _GAP_BUILD))
    base["points"][0]["about_entities"] = ["it"]
    base["points"][1]["quote"] = "An unrelated quote absent from the source."
    base["entities"] = [{"name": "it", "kind": "core:plan"}]
    base["operators"] = json.loads(_gap_operator(
        target_edge={"src": _GAP_BUILD, "dst": _GAP_HEAD}))["operators"]
    retry = _gap_operator(target_edge={"src": "it", "dst": _GAP_HEAD})
    out = extract_session_v2(gap_model(retry, s2=json.dumps(base)), turns)
    assert out["error_census"] == ({"partial_parse": 1} if route else {})
    assert out["stats"]["recovery"].get("s4_out_tokens") == (None if route else 40)
    assert [op["op_type"] for op in out["payload"]["operators"]] == ([] if route else ["IMPL"])


@pytest.mark.parametrize("kind", ["core:plan", "unclassified"])
def test_gap_retry_late_kind_keeps_independent_admitted_writes(gap_model, monkeypatch, kind):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    turns = [*_GAP_TURNS, {"role": "user", "content": "We discussed the ticket fix."}]
    base = json.loads(_gap_points(_GAP_BASE))
    base["entities"] = [{"name": "the ticket fix", "kind": "unclassified"}]
    retry = json.loads(_gap_operator())
    retry["points"].extend(json.loads(_gap_points(_GAP_TAIL))["points"])
    retry["points"][-1]["about_entities"] = ["the ticket fix", "the launch plan"]
    retry["entities"] = [{"name": "the launch plan", "kind": kind}]
    classifier = _stub_classifier()
    classify = classifier.classify_items
    seen = []

    def observe(items):
        seen.extend(item["text"] for item in items)
        return classify(items)

    monkeypatch.setattr(classifier, "classify_items", observe)
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), turns,
                             kind_classifier=classifier)
    assert out["error_census"] == {}
    assert "the launch plan" not in seen
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD, _GAP_TAIL}
    tail = next(p for p in out["embed_list"]["points"] if p["content"] == _GAP_TAIL)
    assert tail["about_entities"] == ["the ticket fix"]
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]
    assert [(e["name"], e["kind"]) for e in out["payload"]["entities"]] == [("the ticket fix", "dev:issue")]


@pytest.mark.parametrize("carrier", ["s2", "prefix", "nullable-relations"])
def test_gap_retry_refused_name_cannot_leave_dangling_references(gap_model, carrier):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.commit_schema import validate_payload_dict
    from tortoise.extractor_v2 import extract_session_v2

    base = json.loads(_gap_points(_GAP_BASE))
    retry = json.loads(_gap_operator())
    if carrier == "nullable-relations":
        retry["relations"] = None
    else:
        (base if carrier == "s2" else retry)["points"][0]["about_entities"] = ["the launch plan"]
    first = json.dumps({"points": retry["points"]})[:-2] + ', {"content":"cut'
    retry["points"].extend(json.loads(_gap_points(_GAP_TAIL))["points"])
    retry["entities"] = [{"name": "the launch plan", "kind": "unclassified"}]
    out = extract_session_v2(gap_model(json.dumps(retry), first=first, s2=json.dumps(base)),
                             _GAP_TURNS, kind_classifier=_stub_classifier())
    assert out["error_census"] == {}
    assert len(out["payload"]["points"]) == 3
    assert not out["payload"]["entities"]
    result, _ = validate_payload_dict(out["payload"])
    assert result.ok, result.errors


def test_gap_retry_held_edge_cannot_certify_the_preview(gap_model):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    name = "the launch plan"
    retry = json.loads(_gap_operator(target_edge={"src": name, "dst": _GAP_HEAD}))
    retry["entities"] = [{"name": name, "kind": "unclassified"}]
    out = extract_session_v2(gap_model(json.dumps(retry)), _GAP_TURNS, kind_classifier=_stub_classifier())
    assert out["error_census"] == {"partial_parse": 1}
    assert not out["payload"]["operators"]
    assert not out["payload"]["entities"]


def test_gap_retry_folded_edge_can_carry_an_independent_grounded_entity(gap_model):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    turns = [{"role": "user", "content": text} for text in (uk, _GAP_HEAD, us, "We discussed the ticket fix.")]
    base = json.loads(_gap_points(uk, us))
    base["operators"] = json.loads(_gap_operator(src=uk))["operators"]
    retry = json.loads(_gap_operator(src=us))
    retry["entities"] = [{"name": name, "kind": "unclassified"}
                         for name in ("the ticket fix", "the launch plan")]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), turns,
                             kind_classifier=_stub_classifier())
    assert out["error_census"] == {}
    assert [(e["name"], e["kind"]) for e in out["payload"]["entities"]] == [("the ticket fix", "dev:issue")]


def test_gap_retry_suffix_fold_cannot_replace_a_previously_admitted_point(gap_model, monkeypatch):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "1")
    shared = "The cache TTL is 20 minutes for " + "ongoing verification of " * 42
    uk, us = shared + "the UK rollout.", shared + "the US rollout."
    quote = "The cache TTL is 20 hours"
    turns = [{"role": "user", "content": text} for text in (uk, _GAP_HEAD, us, quote)]
    retry = json.loads(_gap_points(_GAP_HEAD, uk, us))
    retry["points"][1]["quote"] = quote
    out = extract_session_v2(gap_model(json.dumps(retry), s2=_gap_points(uk)), turns)
    assert out["error_census"] == {"partial_parse": 1}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert sorted(p["source_turn_id"] for p in out["payload"]["points"]) == [0, 1]


@pytest.mark.parametrize("ref", ["full", "capped", "event"])
def test_gap_retry_suffix_fold_resolves_hard_cut_before_number_safe_span(gap_model, ref):
    from tortoise.extractor_v2 import extract_session_v2

    # At 1,000 characters the reference hits the later Point ending in 2.
    # Its number-safe write span instead folds into the earlier Point.
    stem = "ongoing verification of " * 41 + "the invoice is "
    capped, earlier, full = stem + "2", stem.strip(), stem + "200 dollars."
    assert full[:1000] == capped
    if ref == "event":
        turns = [{"role": "user", "content": t} for t in (earlier, full, _GAP_HEAD)]
        base = json.loads(_gap_points(full, earlier))
        base["events"] = [{"content": full, "quote": full, "eventKind": "decision"}]
        retry = _gap_operator(src=earlier, dst=full)
        out = extract_session_v2(gap_model(retry, s2=json.dumps(base)), turns)
        assert out["error_census"] == {}
        edge, = out["payload"]["operators"]
        assert edge["op_type"] == "IMPL"
        assert edge["src"].startswith("pt_") and edge["dst"].startswith("ev_")
        return
    turns = [{"role": "user", "content": t} for t in (earlier + " " + _GAP_HEAD, capped, full)]
    base = json.loads(_gap_points(capped, earlier, full))
    base["operators"] = [{"src": full if ref == "full" else capped, "dst": _GAP_HEAD,
                          "op_type": "NAND"}]
    retry = _gap_operator("NAND", src=_GAP_HEAD, dst=full)
    out = extract_session_v2(gap_model(retry, s2=json.dumps(base)), turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["NAND"]


@pytest.mark.parametrize("op", [
    {"op_type": "BOGUS", "src": _GAP_BASE, "dst": _GAP_HEAD},
    {"op_type": "IMPL", "src": _GAP_BASE, "dst": "absent"},
    {"op_type": "MITIGATES", "src": _GAP_BASE, "dst": _GAP_HEAD},
], ids=["unknown", "missing-claim", "missing-target"])
def test_gap_retry_pruning_cannot_hide_malformed_edges(gap_model, op):
    from tortoise.extractor_v2 import extract_session_v2

    base = json.loads(_gap_points(_GAP_BASE))
    base["points"][0]["quote"] = "A completely unrelated quote absent from the source."
    retry = {**json.loads(_GAP_FULL), "operators": [op]}
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), _GAP_CONV)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_shape_error": 1}
    assert [p["content"] for p in out["payload"]["points"]] == [_GAP_HEAD]


@pytest.mark.parametrize("conflict", [False, True])
def test_gap_retry_folded_event_cannot_rescue_a_pruned_edge(gap_model, conflict):
    from tortoise.extractor_v2 import extract_session_v2

    uk, us = _GAP_LONG + "the UK rollout.", _GAP_LONG + "the US rollout."
    turns = [{"role": "user", "content": text} for text in (_GAP_BASE, _GAP_HEAD, uk, us)]
    base = json.loads(_gap_points(_GAP_BASE))
    base["points"][0]["quote"] = "An unrelated quote absent from the source."
    base["events"] = [{"content": uk, "quote": uk, "eventKind": "decision"}]
    if conflict:
        base["operators"] = json.loads(_gap_operator())["operators"]
    retry = json.loads(_gap_operator("NAND"))
    retry["events"] = [{"content": us, "quote": us, "eventKind": "decision"}]
    out = extract_session_v2(gap_model(json.dumps(retry), s2=json.dumps(base)), turns)
    # Both edges reference the ungrounded base point and are pruned; a
    # discarded edge cannot veto recovery through a raw conflict declaration.
    assert out["error_census"] == {"partial_parse": 1}
    assert len(out["payload"]["events"]) == 1
    assert not out["payload"]["operators"]


@pytest.mark.parametrize("target", ["self", "other"])
def test_gap_retry_unresolved_write_span_cannot_supply_an_endpoint(gap_model, target):
    from tortoise.extractor_v2 import extract_session_v2

    long = _GAP_LONG + "the UK rollout."
    shifted = long.replace("The release", "The  release")
    turns = [{"role": "user", "content": t} for t in (long, _GAP_HEAD)]
    retry = _gap_operator(src=long if target == "self" else _GAP_HEAD, dst=shifted)
    out = extract_session_v2(gap_model(retry, s2=_gap_points(long)), turns)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_shape_error": 1}
    assert not out["payload"]["operators"]


@pytest.mark.parametrize("existing", [False, True])
def test_gap_retry_ordinary_edge_ignores_refused_target_metadata(gap_model, monkeypatch, existing):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "1")
    text, quote = "The cache TTL is 20 minutes.", "The cache TTL is 20 hours."
    base = json.loads(_gap_points(_GAP_BASE, text))
    base["points"][1]["quote"] = quote
    turns = [*_GAP_TURNS, {"role": "user", "content": quote}]
    extra = {"target_edge": {"src": text, "dst": _GAP_HEAD}}
    if existing:
        base["operators"] = json.loads(_gap_operator(**extra))["operators"]
    model = gap_model(_gap_operator() if existing else _gap_operator(**extra), s2=json.dumps(base))
    out = extract_session_v2(model, turns)
    assert out["error_census"] == ({"partial_parse": 1} if existing else {})
    assert [op["op_type"] for op in out["payload"]["operators"]] == ["IMPL"]


def test_gap_retry_write_alias_cannot_supply_an_absent_claim(gap_model, monkeypatch):
    from tortoise.extractor_v2 import extract_session_v2

    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "1")
    text, quote = "The cache TTL is configurable.", "The cache TTL is 20 minutes."
    alias = f"{text} — {quote}"
    base = json.loads(_gap_points(text))
    base["points"][0]["quote"] = quote
    base["entities"] = [{"name": alias, "kind": "core:plan"}]
    turns = [{"role": "user", "content": t} for t in (text, quote, _GAP_HEAD)]
    out = extract_session_v2(gap_model(_gap_operator(src=alias), s2=json.dumps(base)), turns)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_shape_error": 1}
    assert not out["payload"]["operators"]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_gap_retry_rejects_non_json_constant(gap_model, constant):
    from tortoise.extractor_v2 import extract_session_v2

    retry = _GAP_FULL[:-3] + ', "confidence":' + constant + "}]}"
    out = extract_session_v2(gap_model(retry), _GAP_TURNS)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_shape_error": 1}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert [p["content"] for p in out["embed_list"]["points"]] == [_GAP_BASE, _GAP_HEAD]


@pytest.mark.parametrize(("status", "failure"), [(402, "fatal_402_billing"), (401, "fatal_401_auth")])
def test_gap_retry_preserves_escalation_failure(gap_model, status, failure):
    from tests.test_extractor_reliability import _HTTPError
    from tools.longmem_eval.report import _outcome_extraction_health
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(("unused", _HTTPError(status)), length_calls=(2,))
    out = extract_session_v2(model, _GAP_CONV)
    assert model.caps == [16000, 16000, 32000]
    assert out["error_census"] == {"partial_parse": 1, failure: 1}
    assert len(out["errors"]) == 2
    assert out["stats"]["recovery"]["escalated_abort"] == 1
    assert "s4_out_tokens" not in out["stats"]["recovery"]
    gap = out["stats"]["partial_gap_fill"]
    assert (gap["llm"]["attempts"], gap["llm"]["retries"]) == (3, 1)
    assert [p["content"] for p in out["embed_list"]["points"]] == [_GAP_BASE, _GAP_HEAD]
    if status == 402:
        assert _outcome_extraction_health({"error_classes": out["error_census"]}) == "degraded"


def test_gap_retry_escalation_abort_preserves_collapse(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(("unused", TimeoutError(), TimeoutError()), length_calls=(2,), length_reply="")
    out = extract_session_v2(model, _GAP_CONV)
    assert model.caps == [16000, 16000, 32000, 32000]
    assert out["error_census"] == {"partial_parse": 1, "reasoning_collapse": 1, "transient_timeout": 1}
    assert len(out["errors"]) == 3


@pytest.mark.parametrize("original", ["decision", "unclassified"])
def test_gap_retry_rejected_preview_counts_only_selected_terminals(gap_model, monkeypatch, original):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    text = "We decided to publish the release on Friday."
    event = {"content": text, "quote": text}
    entity = {"name": "the launch plan"}
    s2 = {"entities": [{**entity, "kind": "core:plan"}],
          "events": [{**event, "eventKind": original}]}
    retry = {**json.loads(_gap_points(_GAP_HEAD)),
             "entities": [{**entity, "kind": "unclassified"}],
             "events": [{**event, "eventKind": "unclassified"}]}
    turns = [{"role": "user", "content": text},
             {"role": "user", "content": _GAP_HEAD + " We discussed the launch plan."}]
    model = gap_model(json.dumps(retry), s2=json.dumps(s2))
    classifier = _stub_classifier()
    classify = classifier.classify_items
    calls = []

    def observe(items):
        result = classify(items)
        calls.append(len(items))
        if len(calls) == 1:
            result["stats"]["llm"] = {"attempts": 2, "retries": 1}
        return result

    monkeypatch.setattr(classifier, "classify_items", observe)
    out = extract_session_v2(model, turns, kind_classifier=classifier)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert calls[0] == 2
    assert out["stats"]["llm"]["retries"] == 2  # gap correction and classifier retry
    # Both unions shared a classifier call. Only the selected assignments
    # contribute terminal errors, even when the preview was unresolved.
    assert out["classify_later"]["s2"]["items"] == calls[0]
    assert out["classify_later"]["s2"]["unclassified"] == 1
    expected = {"partial_parse": 1}
    if original == "unclassified":
        expected["unclassified_terminal"] = 1
    assert out["error_census"] == expected
    assert [e["kind"] for e in out["payload"]["entities"]] == ["core:plan"]
    if original == "decision":
        assert out["payload"]["events"][0]["eventKind"] == original


def test_gap_retry_rejected_preview_drops_its_classifier_failure(gap_model):
    from tests.test_extractor_v2 import _KeywordEncoder, _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    class FlakyEncoder(_KeywordEncoder):
        def encode(self, texts):
            if any("Northwind" in t for t in texts):
                raise RuntimeError("embed down")
            return super().encode(texts)

    classifier = _stub_classifier()
    classifier.encoder = FlakyEncoder()
    entity = {"name": "Northwind Industries", "kind": "unclassified"}
    retry = {**json.loads(_gap_points(_GAP_HEAD)), "entities": [entity]}
    turns = [*_GAP_TURNS, {"role": "user", "content": "Northwind Industries owns the release."}]
    out = extract_session_v2(gap_model(json.dumps(retry)), turns,
                             kind_classifier=classifier)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert not out["payload"]["entities"]
    # The dropped row's embed failure is reported on the pass but not as a
    # terminal failure of this run.
    assert out["classify_later"]["s2"]["embedding_errors"] == 1
    assert out["error_census"] == {"partial_parse": 1}


@pytest.mark.parametrize("case", ["assigned", "absent", "untyped"])
def test_gap_retry_waits_for_pack_entity_classification(gap_model, case):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    name = "Northwind Industries" if case == "untyped" else "the ticket fix"
    entity = {"name": name, "kind": "unclassified"}
    retry = {**json.loads(_gap_points(_GAP_HEAD)), "entities": [entity]}
    turns = list(_GAP_TURNS)
    if case != "absent":
        turns.append({"role": "user", "content": f"We discussed {name}."})
    model = gap_model(json.dumps(retry))
    out = extract_session_v2(model, turns, kind_classifier=_stub_classifier())
    assert len(model.caps) == 2
    gap = out["stats"]["partial_gap_fill"]
    if case == "assigned":
        assert gap["partial_retry"] == "recovered"
        assert out["error_census"] == {}
        assert [(e["name"], e["kind"]) for e in out["payload"]["entities"]] == [(name, "dev:issue")]
    else:
        assert gap["partial_retry"] == "incomplete"
        assert "s4_out_tokens" not in out["stats"].get("recovery", {})
        if case == "absent":
            assert out["error_census"] == {"partial_parse": 1}
            assert not out["payload"]["entities"]
            assert "entities" not in gap["added_by_section"]
        else:
            assert out["error_census"] == {"partial_parse": 1}
            assert not out["payload"]["entities"]


@pytest.mark.parametrize("prefix_typed", [True, False])
@pytest.mark.parametrize(("name", "kind", "other"), [
    ("the launch plan", "core:plan", "unclassified"),
    ("foo_bar()", "dev:code", "core:goal"),
], ids=["classified", "admitted"])
def test_gap_retry_compares_both_final_entity_kinds(gap_model, prefix_typed, name, kind, other):
    from tests.test_extractor_v2 import _stub_classifier
    from tortoise.extractor_v2 import extract_session_v2

    entities = [{"name": name, "kind": value} for value in (kind, other)]
    if not prefix_typed:
        entities.reverse()
    review = {"entities": entities[:1], **json.loads(_gap_points(_GAP_HEAD))}
    cut = json.dumps(review)[:-2] + ', {"content":"cut'
    model = gap_model(json.dumps({**review, "entities": entities}), first=cut)
    turns = [*_GAP_TURNS, {"role": "user", "content": f"We discussed {name}."}]
    classifier = _stub_classifier() if other == "unclassified" else None
    out = extract_session_v2(model, turns, kind_classifier=classifier)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert [(e["name"], e["kind"]) for e in out["payload"]["entities"]] == [(name, kind)]


def test_gap_retry_respects_s2_implied_support(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    target = {"src": _GAP_BASE, "dst": _GAP_HEAD}
    base = json.loads(_gap_points(_GAP_BASE, _GAP_HEAD))
    base["operators"] = [{"src": _GAP_HEAD, "dst": _GAP_BASE, "op_type": "MITIGATES", "target": target}]

    review = json.loads(_gap_points(_GAP_TAIL))
    cut = json.dumps(review)[:-2] + ', {"content":"cut'
    review["operators"] = [{**target, "op_type": "NAND"}]
    model = gap_model(json.dumps(review), first=cut, s2=json.dumps(base))
    out = extract_session_v2(model, _GAP_TURNS)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"]["partial_parse"] == 1
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert sorted(op["op_type"] for op in out["payload"]["operators"]) == ["IMPL", "MITIGATES"]


@pytest.mark.parametrize("explicit", ["target", "mitigation", "outer-dst"])
def test_gap_retry_implicit_impl_is_already_present(gap_model, explicit):
    from tortoise.extractor_v2 import extract_session_v2

    target = {"src": _GAP_BASE, "dst": _GAP_HEAD}
    mitigation = {"src": _GAP_TAIL, "dst": _GAP_BASE, "op_type": "MITIGATES", "target": target}
    review = {"operators": [mitigation], **json.loads(_GAP_FULL)}
    cut = json.dumps(review)[:-2] + ', {"content":"cut'
    impl = {**target, "op_type": "IMPL"}
    review["operators"].append({
        "target": impl,
        "mitigation": {**mitigation, "target": impl},
        "outer-dst": {**mitigation, "dst": _GAP_HEAD},
    }[explicit])
    out = extract_session_v2(gap_model(json.dumps(review), first=cut), _GAP_TURNS)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert out["error_census"] == {"partial_parse": 1}
    assert sorted(op["op_type"] for op in out["payload"]["operators"]) == ["IMPL", "MITIGATES"]


@pytest.mark.parametrize(("tied", "echo"), [(True, False), (False, False), (False, True), (True, True)],
                         ids=["tied", "successive", "repeated-point", "repeated-tied"])
def test_gap_retry_compares_effective_nand_direction(gap_model, tied, echo):
    from tortoise.extractor_v2 import extract_session_v2

    model = _gap_edge_retry(gap_model, "duplicate-nand")
    turns = _GAP_CONV if tied else _GAP_TURNS
    if echo:
        # An echo cannot move the prefix claim to another turn.
        if tied:
            turns = [*turns, {"role": "user", "content": "Release needs consent."}]
        review = json.loads(model.retry)
        review["points"].append({**review["points"][0], "quote": turns[1 if tied else 0]["content"]})
        model.retry = json.dumps(review)
    out = extract_session_v2(model, turns)
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == ("recovered" if tied else "incomplete")
    assert out["error_census"] == ({} if tied else {"partial_parse": 1})
    claims = {p["id"]: p["content"] for p in out["payload"]["points"]}
    pairs = [(claims[op["src"]], claims[op["dst"]]) for op in out["payload"]["operators"]
             if op["op_type"] == "NAND"]
    assert pairs == ([(_GAP_BASE, _GAP_HEAD), (_GAP_HEAD, _GAP_BASE)] if tied else [(_GAP_HEAD, _GAP_BASE)])


def test_hosted_gap_retry_ineffective_addition(consent_client, monkeypatch, ineffective_gap_retry):
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel.warm_up()
    model, turns = ineffective_gap_retry
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    response = consent_client.post(
        "/v1/sessions", json={"conversation": turns, "session_id": "gap-ineffective"})
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert len(model.caps) == 2
    assert receipt["status"] == "partial"
    assert receipt["errors"]
    assert receipt["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"
    assert "s4_out_tokens" not in receipt["stats"].get("recovery", {})
    assert receipt["extracted"] == 2
    rows = _graph().g.query(
        "MATCH (s:Session {id:'gap-ineffective'})-[:CONTAINS]->(p:Point) "
        "WHERE p.id IN $ids RETURN s.capture_ok, p.content",
        {"ids": [p["id"] for p in receipt["points"]]}).result_set
    assert sorted(rows) == sorted([[False, text] for text in (_GAP_BASE, _GAP_HEAD)])


def test_longmem_gap_retry_ineffective_addition(tmp_path, ineffective_gap_retry):
    from tools.longmem_eval.judge import MockJudge
    from tools.longmem_eval.reader import MockReader
    from tools.longmem_eval.run import run_evaluation

    model, turns = ineffective_gap_retry
    question = {
        "question_id": "gap-ineffective", "question_type": "single-session-user",
        "question": "What does release require?", "answer": "a consent check",
        "question_date": "2025-06-15", "haystack_dates": ["2025-06-14"],
        "haystack_session_ids": ["s0"], "answer_session_ids": ["s0"],
        "haystack_sessions": [[*turns[:-1], {**turns[-1], "has_answer": True}]],
    }
    (outcome,), report = run_evaluation(
        [question], reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
        split="s", work_dir=str(tmp_path), ingest_mode="v2", extractor_model=model)
    assert len(model.caps) == 2
    assert outcome["valid"] is False
    assert outcome["error_classes"]["partial_parse"] == 1
    assert report["integrity"]["valid"] is False
    assert report["integrity"]["n_failed"] == 0
    assert report["integrity"]["error_census"]["partial_parse"] == 1


def test_gap_retry_preserves_escaped_metadata_in_a_complete_prefix(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    cut = _GAP_CUT.replace('{"content":', '{"note":"\\ud83d","content":', 1)
    model = gap_model("{}", first=cut)
    out = extract_session_v2(model, _GAP_CONV)
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert out["error_census"] == {"partial_parse": 1}
    assert len(model.caps) == 2


def test_gap_retry_refused_echo_cannot_prune_a_prefix_operator(gap_model):
    from tortoise.extractor_v2 import extract_session_v2

    item = {"src": _GAP_BASE, "dst": _GAP_HEAD, "op_type": "IMPL"}
    prefix = {"operators": [item], **json.loads(_gap_points(_GAP_HEAD))}
    cut = json.dumps(prefix)[:-2] + ', {"content":"cut'
    retry = {"operators": [item], **json.loads(_GAP_FULL)}
    retry["points"].append({"content": _GAP_BASE})
    out = extract_session_v2(gap_model(json.dumps(retry), first=cut), _GAP_CONV)
    assert out["embed_list"]["operators"][0]["dst"] == _GAP_HEAD
    assert out["error_census"] == {"partial_parse": 1}
    assert out["stats"]["partial_gap_fill"]["missing_quote_additions"] == 1
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}


def test_gap_retry_surfaces_verifier_failure_on_the_tail(gap_model, monkeypatch):
    from tortoise import admission
    from tortoise.extractor_v2 import extract_session_v2

    original = admission.verify_quote_in_source

    def fail_tail(quote, content, *args, **kwargs):
        if content == _GAP_TAIL:
            raise RuntimeError("tail verification failed")
        return original(quote, content, *args, **kwargs)

    monkeypatch.setattr(admission, "verify_quote_in_source", fail_tail)
    out = extract_session_v2(gap_model(_GAP_FULL), _GAP_CONV)
    assert out["error_census"] == {"partial_parse": 1, "gap_fill_sourcing_error": 1}
    assert len(out["errors"]) == 2
    assert out["stats"]["partial_gap_fill"]["sourcing_check_error"] is True
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}


@pytest.mark.parametrize("timeout", [False, True])
def test_gap_retry_exhausted_parse_budget_counts_every_attempt(gap_model, timeout):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(("invalid", TimeoutError("parse retry timed out") if timeout else "invalid"))
    out = extract_session_v2(model, _GAP_CONV)
    assert model.caps == [16000, 16000, 16000]
    stats = out["stats"]
    gap = stats["partial_gap_fill"]
    assert gap["partial_retry"] == "incomplete"
    assert (gap["llm"]["attempts"], gap["llm"]["retries"]) == (3, 2)
    assert stats["llm"]["retries"] == 2
    assert stats["llm"]["completion_tokens"] == (60 if timeout else 120)
    failure = "transient_timeout" if timeout else "parse_error"
    assert out["error_census"] == {"partial_parse": 1, failure: 1}
    assert len(out["errors"]) == 2
    assert any(e.startswith("gap-fill output partial") for e in out["errors"])
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert "s4_out_tokens" not in stats.get("recovery", {})


@pytest.mark.parametrize("escalated", [True, False])
def test_gap_retry_never_reopens_a_terminal_attempt(gap_model, escalated):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(_GAP_CUT, first="invalid", length_calls=(1,) if escalated else ())
    out = extract_session_v2(model, _GAP_CONV)
    assert model.caps == [16000, 32000 if escalated else 16000]
    assert out["error_census"] == {"partial_parse": 1}
    assert any(e.startswith("gap-fill output partial") for e in out["errors"])
    assert {p["content"] for p in out["embed_list"]["points"]} == {_GAP_BASE, _GAP_HEAD}
    assert "s4_out_tokens" not in out["stats"].get("recovery", {})
    assert out["stats"]["partial_gap_fill"]["partial_retry"] == "incomplete"


@pytest.mark.parametrize("recovered", [True, False])
def test_gap_retry_keeps_one_length_escalation(gap_model, recovered):
    from tortoise.extractor_v2 import extract_session_v2

    model = gap_model(_GAP_FULL, length_calls=(2,) if recovered else (2, 3))
    out = extract_session_v2(model, _GAP_CONV)
    assert model.caps == [16000, 16000, 32000]
    expected = {_GAP_BASE, _GAP_HEAD, _GAP_TAIL} if recovered else {_GAP_BASE, _GAP_HEAD}
    assert {p["content"] for p in out["embed_list"]["points"]} == expected
    stats = out["stats"]
    assert stats["llm"]["completion_tokens"] == 120
    assert stats["recovery"]["truncation_completion_tokens_s4"] == (40 if recovered else 60)
    if recovered:
        assert out["errors"] == []
        assert out["error_census"] == {}
        assert stats["recovery"]["s4_out_tokens"] == 60
    else:
        assert out["error_census"] == {"partial_parse": 1, "truncated_parse_error": 1}
        assert any(e.startswith("gap-fill output partial") for e in out["errors"])
        assert "s4_out_tokens" not in stats["recovery"]


@pytest.mark.parametrize("partial_s2", [False, True])
def test_gap_retry_cannot_clear_a_remaining_sdk_error(sdk, monkeypatch, gap_model, partial_s2):
    model = gap_model(_GAP_FULL if partial_s2 else _GAP_CUT, partial_s2=partial_s2)
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    receipt = sdk._capture_session(_GAP_CONV)
    assert len(model.caps) == 2
    assert receipt["ok"] is False
    assert receipt["extracted"] == (3 if partial_s2 else 2)
    assert len(receipt["diagnostics"]) == 1
    assert receipt["diagnostics"][0].startswith(
        "S2 output partial" if partial_s2 else "gap-fill output partial")


# ── #2335 WI-2: the customer-facing error contract (headline + diagnostics) ─

def test_capture_error_contract_partial_headline(sdk, monkeypatch):
    """#2335 WI-2: a partial-S2 error reaches the resp as a HUMAN headline
    (no stage names / jargon) with the raw detail in diagnostics."""
    import tortoise.extractor_v2 as ev2

    def _v2_out(*a, **kw):
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": None,
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [],
            "minted_kinds": [],
            "errors": [
                "S2 output partial — truncated tail dropped "
                "(embed list incomplete)"],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {"partial_parse": 1},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    # headline: human, no STAGE NAMES / internal jargon tokens
    headline = res["errors"][0]
    for tok in ("S2", "S4", "truncated", "embed list", "tail dropped",
                "stage", "partial"):
        assert tok.lower() not in headline.lower(), (headline, tok)
    # the headline names the failing pass in plain words + TRUE recovery
    assert "first pass" in headline.lower(), headline
    assert "retry" in headline.lower(), headline
    # raw detail preserved in diagnostics
    assert res["diagnostics"] == [
        "S2 output partial — truncated tail dropped (embed list incomplete)"]
    # the report hook (bug_report.yml placeholder) rides the errored resp
    assert res["report_url"].endswith(
        "issues/new?template=bug_report.yml"), res["report_url"]


def test_capture_clean_has_empty_diagnostics(sdk):
    """#2335 WI-2: a clean capture carries diagnostics == [] (always-present
    additive field, empty on success)."""
    res = sdk._capture_session(CONV)
    assert res["ok"] is True
    assert res["diagnostics"] == []
    # no report hook on a clean capture
    assert "report_url" not in res


def test_capture_error_contract_unmapped_passthrough(sdk, monkeypatch):
    """#2335 WI-2: an UNMAPPED error passes through unchanged in BOTH errors
    and diagnostics (fail-safe — a new extractor error is never hidden)."""
    import tortoise.extractor_v2 as ev2

    def _v2_out(*a, **kw):
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": None,
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [],
            "errors": ["RuntimeError: provider returned 500"],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    assert res["errors"] == ["RuntimeError: provider returned 500"]
    assert res["diagnostics"] == ["RuntimeError: provider returned 500"]
    # unmapped errors still carry the report hook (recovery is truthful)
    assert "report_url" in res and res["report_url"].endswith(
        "issues/new?template=bug_report.yml")


def test_capture_error_contract_stage_failure_headlines(sdk, monkeypatch):
    """#2335 WI-2 (D7 Step-1): the STAGE-FAILURE families (S1/S2/S4/S5 —
    live exception text, prefix-matched) reach the resp as human headlines
    with NO stage names / exception types; raw detail stays in diagnostics."""
    import tortoise.extractor_v2 as ev2

    def _v2_out(*a, **kw):
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": None,
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [],
            "errors": [
                "S1 chunk failed: TimeoutError: read timed out",
                "2/3 S1 chunks failed",
                "S2 failed: ValueError: bad json",
                "S4 failed: RuntimeError: boom — kept S2 output",
                "gap-fill failed: RuntimeError: gap boom — kept S2 output",
                "gap-fill sourcing check failed: ValueError: src boom — "
                "additions refused (unverified)",
                "S5 failed: ConnectionError: reset",
            ],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
    res = sdk._capture_session(CONV)
    assert res["ok"] is False
    for headline in res["errors"]:
        for tok in ("S1", "S2", "S4", "S5", "ValueError", "RuntimeError",
                    "TimeoutError", "ConnectionError", "boom", "json",
                    "read timed out", "reset", "2/3"):
            assert tok.lower() not in headline.lower(), (headline, tok)
        assert "retry" in headline.lower(), headline
    # raw detail (TypeName prefix preserved) rides diagnostics
    assert res["diagnostics"] == [
        "S1 chunk failed: TimeoutError: read timed out",
        "2/3 S1 chunks failed",
        "S2 failed: ValueError: bad json",
        "S4 failed: RuntimeError: boom — kept S2 output",
        "gap-fill failed: RuntimeError: gap boom — kept S2 output",
        "gap-fill sourcing check failed: ValueError: src boom — "
        "additions refused (unverified)",
        "S5 failed: ConnectionError: reset"]


# ── #2335 WI-2b: TRUE retry — a FAILED session's re-capture re-attempts ──

def test_capture_true_retry_failed_session_reattempts(sdk, monkeypatch):
    """#2335 WI-2b: a capture that FAILS (extraction errors) records
    capture_ok=False; a SAME-session re-capture RE-ATTEMPTS extraction
    (not a no-op replay) and, on success, records capture_ok=True."""
    import tortoise.extractor_v2 as ev2
    calls = {"n": 0}

    def _v2_fail_then_succeed(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "session_id": kw.get("session_id", "s"),
                "story_arc": "", "embed_list": {},
                "search": {"mode": "embedded", "degraded": True},
                "payload": None,
                "chain_notes": [], "link_before_create": [], "supersessions": [],
                "warnings": [], "minted_kinds": [],
                "errors": ["RuntimeError: provider returned 500"],
                "stats": {"llm": {"calls": 1}, "recovery": {}},
                "error_census": {},
            }
        # second attempt succeeds with a real payload
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "story", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": {"entities": [], "events": [], "points": [
                {"content": "the retry worked", "pointKind": "statement",
                 "about_entities": []}], "operators": []},
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_fail_then_succeed)

    conv = [{"role": "user", "content": "we decided X"}]
    sid = "retry-session-2335"
    # First capture FAILS (extraction error; turn points + Session land).
    res1 = sdk._capture_session(conv, session_id=sid)
    assert res1["ok"] is False, res1
    # Same-session re-capture RE-ATTEMPTS (not "replayed").
    res2 = sdk._capture_session(conv, session_id=sid)
    assert res2["extraction_mode"] != "replayed", res2
    assert res2["ok"] is True, res2
    assert calls["n"] == 2, "the retry must re-run extraction"
    proj = sdk._get_proj()
    ok_row = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok",
        params={"sid": sid}).result_set
    assert ok_row and ok_row[0][0] is True, ok_row


def test_capture_succeeded_session_still_replays(sdk, monkeypatch):
    """#2335 WI-2b: a SUCCEEDED capture's same-session re-capture is STILL a
    no-op replay (the #1727 invariant is preserved for successes)."""
    import tortoise.extractor_v2 as ev2
    calls = {"n": 0}

    def _v2_ok(*a, **kw):
        calls["n"] += 1
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "story", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": {"entities": [], "events": [], "points": [
                {"content": "worked", "pointKind": "statement",
                 "about_entities": []}], "operators": []},
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_ok)

    conv = [{"role": "user", "content": "we decided X"}]
    sid = "success-session-2335"
    res1 = sdk._capture_session(conv, session_id=sid)
    assert res1["ok"] is True
    res2 = sdk._capture_session(conv, session_id=sid)
    assert res2["extraction_mode"] == "replayed", res2
    assert res2["points"] == []
    assert calls["n"] == 1, "a succeeded session's re-capture must NOT re-extract"


def test_capture_true_retry_v2_only_m2_failed_session_replays(
        sdk, monkeypatch):
    """#2335 WI-2b / review (PR #2473): TRUE retry is a v2-lane feature. A
    FAILED M2 capture leaves LIVE partial claims (ULID ids, in-capture-only
    dedup — the #1727 duplicate hazard); its same-session re-POST must NOT
    re-run M2 (that would mint duplicates) — it replays (safe no-op)."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    calls = {"n": 0}

    class _PartialFailingSessionExtractor:
        """Emits ONE live claim then raises — the partial-emission case that
        makes an M2 re-run duplicate (live ULID claims + in-capture-only
        dedup)."""
        version = "partial-m2@0"

        def run(self, transcript, source_id, api):
            calls["n"] += 1
            api.add_point("decision: ship serve first", {"source": source_id})
            raise RuntimeError("provider rate limited mid-run")

    monkeypatch.setattr(
        "tortoise.sdk._build_session_llm_extractor",
        lambda: _PartialFailingSessionExtractor())
    conv = [{"role": "user", "content": "we decided X"}]
    sid = "m2-failed-2335"
    res1 = sdk._capture_session(conv, session_id=sid)
    assert res1["ok"] is False, res1
    assert res1["extracted"] >= 1, "m2 partial claim must land live"
    proj = sdk._get_proj()
    live1 = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE coalesce(p.is_episodic,false) <> true RETURN count(p)",
        params={"sid": sid}).result_set[0][0]
    assert live1 == res1["extracted"], "live claims must be CONTAINS-wired"
    # Same-session re-capture under m2: REPLAY (no re-extraction — no dup).
    res2 = sdk._capture_session(conv, session_id=sid)
    assert res2["extraction_mode"] == "replayed", res2
    assert res2["points"] == []
    assert calls["n"] == 1, "m2 failed session must NOT re-extract on re-POST"
    live2 = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE coalesce(p.is_episodic,false) <> true RETURN count(p)",
        params={"sid": sid}).result_set[0][0]
    assert live2 == live1, "no duplicate claims minted on m2 re-POST"
    # capture_ok stays False (the failed attempt) + extractor recorded m2.
    row = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": sid}).result_set
    assert row[0][0] is False, row
    assert row[0][1] == "m2", row


def test_capture_true_retry_heals_unstamped_first_attempt(
        sdk, monkeypatch):
    """#2335 WI-2b / review (PR #2473): a retry heals the failed first
    attempt's provenance gap. Attempt 1: v2 extraction writes a CLAIM + an
    error, AND the Event mint FAILS (monkeypatched raise) — the claim lands
    live, CONTAINS-wired, UNSTAMPED (no eventId), capture_ok False.
    Attempt 2 (retry): re-extraction graph-content-hash-FOLDS the claim onto
    its existing node (dedup=content_hash_hit — NOT in the minted set) + the
    mint now succeeds — the retry's heal stamps this session's CONTAINS-wired
    non-episodic claim nodes lacking eventId."""
    import tortoise.extractor_v2 as ev2
    import tortoise.sdk as sdk_mod
    calls = {"n": 0}
    real_create_event = sdk._create_event
    _CLAIM = {"id": "pt_" + sdk_mod._content_hash("the suburbs are home now"),
              "content": "the suburbs are home now", "pointKind": "statement",
              "about_entities": []}
    _ERR = ["S4 failed: ValueError: bad json — kept S2 output"]

    def _v2_out(*a, **kw):
        calls["n"] += 1
        return {
            "session_id": kw.get("session_id", "s"),
            "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": {"entities": [], "events": [],
                        "points": [dict(_CLAIM)], "operators": []},
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [],
            "errors": _ERR if calls["n"] == 1 else [],
            "stats": {"llm": {"calls": 1}, "recovery": {}},
            "error_census": {},
        }
    monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
    conv = [{"role": "user", "content": "we decided X"}]
    sid = "heal-2335"

    # Attempt 1: extraction writes the claim + errors; the Event mint FAILS
    # (simulated) — the claim stays live but UNSTAMPED.
    def _fail_mint(*a, **kw):
        raise RuntimeError("simulated mint failure")
    monkeypatch.setattr(sdk, "_create_event", _fail_mint)
    res1 = sdk._capture_session(conv, session_id=sid)
    assert res1["ok"] is False, res1
    assert res1["extracted"] >= 1, "attempt-1 claim must land"
    proj = sdk._get_proj()
    unstamped1 = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(n:Point) "
        "WHERE n.eventId IS NULL AND "
        "coalesce(n.is_episodic, false) <> true RETURN n.id",
        params={"sid": sid}).result_set
    assert len(unstamped1) == res1["extracted"], (
        f"attempt-1 claim must be CONTAINS-wired + un-stamped: "
        f"{len(unstamped1)} vs {res1['extracted']}")

    # Attempt 2 (TRUE retry): claim folds onto the existing node
    # (content_hash_hit) + mint succeeds + the heal stamps it.
    monkeypatch.setattr(sdk, "_create_event", real_create_event)
    res2 = sdk._capture_session(conv, session_id=sid)
    assert res2["ok"] is True, res2
    assert res2["extraction_mode"] != "replayed", res2
    unstamped2 = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(n:Point) "
        "WHERE n.eventId IS NULL AND "
        "coalesce(n.is_episodic, false) <> true RETURN count(n)",
        params={"sid": sid}).result_set[0][0]
    assert unstamped2 == 0, (
        f"retry must heal the un-stamped claim ({len(unstamped1)} -> "
        f"{unstamped2})")


def test_apply_supersessions_concurrent_divergent_fold_one_wins(
        tmp_path, monkeypatch):
    """#2242 indicator 3: two threads drive apply_supersessions on the SAME
    shared server graph (two TortoiseSDKs with the SAME db_path — the docker
    redirect derives one test_* server graph per path) superseding the same
    live Object with DIVERGENT successors, barrier-synced INSIDE the fold so
    BOTH threads pass the terminal/visible gates (both probe race-O live) and
    emit before either folds. Exactly ONE fold lands (applied total == 1),
    the loser warns (the live-path CAS "lost a concurrent race"), the end
    state is a SINGLE successor. Pre-fix (unconditional SET): both folds land
    → applied == 2, silent last-wins. Server-mode single-statement atomicity
    is the mechanism under test (metering.py doctrine) → docker lane only."""
    if not _server_uri_set():
        pytest.skip("requires TORTOISE_DB_URI (docker test-server lane)")
    import threading

    from tortoise.commit_ops import apply_supersessions

    shared = str(tmp_path / "race-shared.db")
    sdk1 = TortoiseSDK(shared)
    sdk2 = TortoiseSDK(shared)  # SAME path → SAME derived test_* graph
    proj1 = sdk1._get_proj()
    proj2 = sdk2._get_proj()
    try:
        sdk1.create_entity("object", "race-O", objectKind="core:strategy")
        sdk1.create_entity("object", "race-B", objectKind="core:strategy")
        sdk1.create_entity("object", "race-C", objectKind="core:strategy")
        # REVIEW (round 1, P1): assert the PREMISE before racing — BOTH projs
        # must resolve the SAME shared server graph with exactly ONE live
        # race-O. A double-fold could otherwise be SDK aliasing (each thread
        # folded its OWN race-O) rather than a server-atomicity gap; the
        # premise assert turns any aliasing into a deterministic pre-race
        # failure instead of a ~4% post-race flake. If the redirect ever
        # splits, every run fails HERE loudly.
        #
        # ⚠️ The liveness half goes through `live._live_only`, the product's OWN
        # NULL-tolerant predicate — NOT the literal `{status:'live'}` this leg
        # used to spell. Since #9974 R1 an Object is born with NO stored status
        # (derived-or-absent) and an absent status READS live, so a literal
        # equality matches ZERO rows for every newborn entity (`null` is never
        # `= 'live'`; a WHERE that is not `true` is false). The literal form was
        # a second, divergent copy of the liveness rule that silently stopped
        # agreeing with the product's.
        for label, proj in (("proj1", proj1), ("proj2", proj2)):
            n = proj.g.query(
                "MATCH (o:Object {name:'race-O'}) RETURN count(o)",
            ).result_set[0][0]
            assert n == 1, f"{label} must see exactly ONE race-O: {n}"
        n1 = proj1.g.query(
            "MATCH (o:Object {name:'race-O'}) "
            f"WHERE {_live_only('o.status')} RETURN count(o)",
        ).result_set[0][0]
        n2 = proj2.g.query(
            "MATCH (o:Object {name:'race-O'}) "
            f"WHERE {_live_only('o.status')} RETURN count(o)",
        ).result_set[0][0]
        assert n1 == 1 and n2 == 1, (
            f"both projs must see the SAME live race-O: proj1={n1} "
            f"proj2={n2}")
        barrier = threading.Barrier(2)
        orig = proj1.__class__._fold_object_superseded

        def _synced(self, ev, *, cas=False):
            barrier.wait(timeout=15)  # both threads passed the gates+emit
            return orig(self, ev, cas=cas)  # forward cas (commit_ops → True)

        monkeypatch.setattr(proj1.__class__, "_fold_object_superseded",
                            _synced)
        results: list = []

        def _run(sdk_, proj_, sby):
            warns: list[str] = []
            applied = apply_supersessions(
                proj_, sdk_,
                [{"superseded": "race-O", "supersedes_by": sby,
                  "evidence": "race"}],
                session_id=f"sess_race_{sby}", warn=warns.append)
            results.append((applied, warns, sby))

        t1 = threading.Thread(target=_run, args=(sdk1, proj1, "race-B"))
        t2 = threading.Thread(target=_run, args=(sdk2, proj2, "race-C"))
        t1.start()
        t2.start()
        t1.join(30)
        t2.join(30)
        assert not t1.is_alive() and not t2.is_alive(), "threads deadlocked"
        applied_total = sum(r[0] for r in results)
        # one node-count backstop: even if aliasing slipped past the premise
        # race (both threads folded DIFFERENT race-O nodes), the double-fold
        # signature would show 2 nodes here — a test-infra failure, not a
        # product bug.
        total_race_o = proj1.g.query(
            "MATCH (o:Object {name:'race-O'}) RETURN count(o)",
        ).result_set[0][0]
        assert total_race_o == 1, f"aliasing: {total_race_o} race-O nodes"
        assert applied_total == 1, f"exactly ONE fold must land: {results}"
        warn_joined = " | ".join(w for r in results for w in r[1])
        assert "lost a concurrent race" in warn_joined, \
            f"loser must warn (live-path CAS): {warn_joined}"
        rows = proj1.g.query(
            "MATCH (o:Object {name:'race-O'}) RETURN o.status, o.supersededBy",
        ).result_set
        assert rows and rows[0][0] == "superseded"
        assert rows[0][1] in ("race-B", "race-C"), \
            f"single successor, never both: {rows}"
        assert _object_superseded_events(proj1) == 2, (
            "both commits journaled (emit-before-fold; the concurrent "
            "journal-order residual is documented — rebuild resolves "
            "last-wins as today)")
    finally:
        sdk1.close()
        sdk2.close()
        # monkeypatch auto-restores at teardown even on exceptions


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8818: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. ``POST /v1/sessions`` is the
    route this file reads most and it is not exempt from the bound. The
    plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/sessions")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post(route[1], json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post(route[1], json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/sessions answered" in message


# ── #15138: the capture receipt carries the additive `filing` block ────

def test_capture_receipt_carries_filing_quality(sdk):
    """#15138: the capture path RECORDS what it filed, on the day it files it.

    The block is additive and always present, and it is measured from the graph
    over the ids this capture minted — so the number describes what landed. The
    verdict for the offline mock's own extraction is asserted by CLASS, not by a
    hard-coded string: a mock that stops wiring operators must flip the verdict
    to a flagged one, which is exactly the regression this signal exists to
    surface (and the reason this test asserts membership in the flagged set
    only when the counts say no structure exists).
    """
    from tortoise import filing_quality as fq

    res = sdk._capture_session(CONV)
    block = res["filing"]
    for key in ("verdict", "points", "operators", "objects", "subjects",
                "sources", "edges", "reason"):
        assert key in block, block
    assert block["verdict"] in fq.VERDICTS
    # ⛔ `measured` is ALWAYS present (#15138 review P2-5). It used to be
    # omitted on success, which made a monitor that branches on it KeyError
    # precisely on the good path.
    assert block["measured"] is True
    assert block["points"] >= 1
    # The verdict must AGREE with the counts it reports — the block cannot say
    # "structured" over a zero-operator, zero-entity shape.
    shape = fq.FilingShape(points=block["points"],
                           operators=block["operators"],
                           objects=block["objects"],
                           subjects=block["subjects"])
    assert block["verdict"] == fq.classify(shape)[0]


def test_replay_capture_reports_filing_as_not_measured(sdk):
    """A replay runs no extraction — it must not report a clean zero (#15138)."""
    res = sdk._capture_session(CONV)
    sid = res["session_id"]
    replay = sdk._capture_session(CONV, session_id=sid)
    assert replay["extraction_mode"] == "replayed"
    assert replay["filing"]["measured"] is False
    assert "no extraction ran" in replay["filing"]["reason"]


def test_empty_capture_receipt_carries_the_filing_block(sdk):
    """#15138 review P2-1: the block is documented ALWAYS present, and the two
    early returns (blank session id, empty transcript) used to omit it — which
    also made the `empty` verdict unreachable from the per-ingest path."""
    from tortoise.sdk import _FILING_BLOCK_KEYS

    for conv in ([{"role": "user", "content": "   "}],):
        res = sdk._capture_session(conv)
        assert res["ok"] is False
        assert "filing" in res, res.keys()
        assert res["filing"]["verdict"] == "empty"
        assert set(_FILING_BLOCK_KEYS) <= set(res["filing"])


def test_the_dedup_arm_is_not_a_coverage_gap__and_a_missing_id_is(sdk):
    """#15138 review P2-3/P2-4: "minted nothing" has two causes.

    The earlier version of this test re-captured the same conversation, which
    takes the **replay** arm (`extracted == []`), so it never reached the dedup
    arm at all — its assertion named "folded onto existing nodes" while the
    code it passed through said "no extraction ran". Both arms are exercised
    here, directly.
    """
    from tortoise.sdk import _capture_filing_block
    from tortoise.write_verb import DEDUP_CONTENT_HASH_HIT

    folded = _capture_filing_block(
        object(), "s1",
        [{"claim": "a", "dedup": DEDUP_CONTENT_HASH_HIT},
         {"claim": "b", "dedup": DEDUP_CONTENT_HASH_HIT}], {})
    assert folded["verdict"] == "not_applicable", folded
    assert "folded onto existing nodes" in folded["reason"]

    # A claim the extractor calls NEW but which came back WITHOUT an id is a
    # broken provenance stamp — the regression this block exists to surface.
    # It must NOT be filed under the same `not_applicable` as ordinary folding.
    unstamped = _capture_filing_block(
        object(), "s1", [{"claim": "a", "dedup": "new", "id": None}], {})
    assert unstamped["verdict"] == "unmeasurable", unstamped
    assert "no id" in unstamped["reason"]


def test_a_replay_is_not_applicable_never_unmeasurable(sdk):
    res = sdk._capture_session(CONV)
    again = sdk._capture_session(CONV, session_id=res["session_id"])
    assert again["filing"]["verdict"] == "not_applicable"
    assert "no extraction ran" in again["filing"]["reason"]


def test_the_filing_failure_arm_has_the_same_shape_as_the_success_arm(sdk):
    """#15138 review P2-2: a monitor reading `receipt["filing"]["points"]` — or
    branching on `filing["measured"]` — must not KeyError on either arm.

    ⛔ Both blocks are built by the REAL paths. An earlier version passed
    `object()` as the projection for the "success" sample, so `measure()`
    swallowed an AttributeError and the success arm was itself a FAILURE block;
    the assertion then held even with `measured` reverted to failure-only, so it
    could not fail for the regression it is named after (mutation-verified).
    """
    captured_block = sdk._capture_session(CONV)
    captured = captured_block["filing"]                 # measured for real
    assert captured["measured"] is True
    assert captured["verdict"] in ("structured", "sparse", "thin",
                                   "points_only", "no_operator_layer")

    replay = sdk._capture_session(                      # the not-measured arm
        CONV, session_id=captured_block["session_id"])["filing"]
    assert replay["measured"] is False

    # The key sets are identical, in BOTH directions.
    assert set(captured) == set(replay), set(captured) ^ set(replay)
    for key in ("verdict", "points", "operators", "objects", "subjects",
                "sources", "edges", "reason", "measured"):
        assert key in captured and key in replay


def test_credit_pause_stores_turns_and_retries(consent_client, monkeypatch):
    from tortoise import credit_ledger
    _opt_in()
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(credit_ledger, "check_paid_capture", lambda _: True)
    body = {"conversation": _CONV, "session_id": "credit-pause", "harness": "claude"}
    response = consent_client.post("/v1/sessions", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["extraction_mode"] == "credit-paused"
    assert response.json()["credit_pause_reason"] == "cap"
    assert _session_count() == 1
    turn_ids = [f"credit-pause_t{i}" for i in range(len(_CONV))]
    stored_turns = _graph().g.query(
        "MATCH (p:Point) WHERE p.id IN $ids RETURN count(p)",
        params={"ids": turn_ids},
    ).result_set[0][0]
    assert int(stored_turns) == len(_CONV), "the paused store must keep every turn Point"
    monkeypatch.setattr(credit_ledger, "check_paid_capture", lambda _: False)
    with monkeypatch.context() as patch:
        patch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        replay = consent_client.post("/v1/sessions", json=body)
        assert replay.json()["extraction_mode"] == "m2-retry-deferred"
    response = consent_client.post("/v1/sessions", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["extraction_mode"].startswith("llm")


def test_incremental_capture_growing_snapshots(sdk, monkeypatch):
    import tortoise.extractor_v2 as ev2

    calls = []

    def extract(model, conversation, **kwargs):
        active = [(i, t["content"]) for i, t in enumerate(conversation) if t["content"]]
        calls.append(active)
        return {"payload": {"points": [{"id": f"claim_{i}", "source_turn_id": i, "content": text, "pointKind": "statement",
                                         "about_entities": []} for i, text in active]},
                "stats": {"llm": {"calls": 1}}}

    monkeypatch.setattr(ev2, "extract_session_v2", extract)
    turns = []
    for i in range(5):
        text = f"The revised crate capacity is {24 + i} jars."
        turns.append({"role": "user", "content": text})
        result = sdk.ingest_knowledge(conversation=turns, session_id="growing")
        assert result["ok"] and result["extracted"] == 1, (i, calls, result)
        assert calls[-1] == [(i, text)]
        for _ in range(2):
            replay = sdk.ingest_knowledge(conversation=turns, session_id="growing")
            assert replay["extraction_mode"] == "replayed"
            assert replay["points"] == []
        assert len(calls) == i + 1
    rows = sdk._get_proj().g.ro_query(
        "MATCH (p:Point)-[r:extractedFrom]->(s:Source {url:'session:growing'}) "
        "RETURN p.content, p.source_turn_id, r.sourceVersion").result_set
    assert len({version for _, _, version in rows}) == 5
    assert {(text, int(index)) for text, index, _ in rows} == {
        (turn["content"], i) for i, turn in enumerate(turns)}


def test_incremental_hosted_capture(consent_client, monkeypatch):
    import tortoise.extractor_v2 as ev2

    _opt_in()
    calls = []

    def extract(model, conversation, **kwargs):
        from tortoise.extraction_checkpoint import prior_context

        calls.append(([t["content"] for t in conversation], prior_context()))
        return {"payload": {"points": [{"id": f"capacity_{len(calls)}",
                                         "content": conversation[-1]["content"],
                                         "pointKind": "statement"}]},
                "stats": {"llm": {"calls": 1}}}

    monkeypatch.setattr(ev2, "extract_session_v2", extract)
    turns = []
    for count in (24, 28):
        turns.append({"role": "user", "content": f"Each crate now holds {count} jars."})
        for _ in range(2):
            response = consent_client.post("/v1/sessions", json={
                "session_id": "hosted-growth", "conversation": turns})
            assert response.status_code == 200, response.text
    assert len(calls) == 2
    assert calls[1][0] == ["", turns[1]["content"]]
    assert turns[0]["content"] in calls[1][1]
    rows = _graph().g.ro_query(
        "MATCH (s:Session {id:'hosted-growth'})-[:CONTAINS]->(p:Point) "
        "RETURN p.pointKind, p.content").result_set
    assert {text for kind, text in rows if kind == "statement"} == {t["content"] for t in turns}
    assert len([kind for kind, _ in rows if kind == "event"]) == 2


def test_incremental_gap_failure(sdk, monkeypatch):
    from tests.test_11534_partial_gap import _conv, _Model

    model = _Model(gap_raises=True)
    monkeypatch.setenv("TORTOISE_PARTIAL_GAP_FILL", "1")
    monkeypatch.setattr("tortoise.sdk._V2SessionMock", lambda: model)
    first = sdk._capture_session(_conv(), session_id="gap-retry")
    assert not first["ok"] and "gap_fill" in model.calls
    model.calls.clear()
    model.gap_raises = False
    second = sdk._capture_session(_conv(), session_id="gap-retry")
    assert second["ok"], second["errors"]
    assert "gap_fill" in model.calls
    assert "s1" not in model.calls and "s2" not in model.calls


def test_incremental_concurrent_capture(sdk, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import tortoise.extractor_v2 as ev2

    calls = []
    extract = ev2.extract_session_v2

    def counted(*args, **kwargs):
        calls.append(1)
        return extract(*args, **kwargs)

    monkeypatch.setattr(ev2, "extract_session_v2", counted)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: sdk._capture_session(CONV, session_id="twice"), range(2)))
    assert all(r["ok"] for r in results)
    assert sum(r["extraction_mode"] == "replayed" for r in results) == 1
    assert len(calls) == 1


def test_incremental_late_commit_retry(sdk, monkeypatch):
    import tortoise.extractor_v2 as ev2

    stamp = sdk._stamp_capture_attempt_state
    monkeypatch.setattr(sdk, "_stamp_capture_attempt_state",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("late failure")))
    first = sdk._capture_session(CONV, session_id="retry-commit")
    assert first["extracted"] > 0
    assert any("state write failed" in w for w in first["warnings"])
    monkeypatch.setattr(sdk, "_stamp_capture_attempt_state", stamp)
    monkeypatch.setattr(ev2, "extract_session_v2", lambda *a, **kw: pytest.fail("re-extracted"))
    retry = sdk._capture_session(CONV, session_id="retry-commit")
    assert retry["ok"] and retry["stats"]["llm"]["calls"] == 0
    assert sdk._capture_session(CONV, session_id="retry-commit")["extraction_mode"] == "replayed"


def test_incremental_shift_compaction_and_reorder():
    from tortoise.extraction_checkpoint import delta

    turns = [{"role": "user", "content": f"Observation {i}."} for i in range(501)]
    original = delta(turns[:500], [])[0]
    moved, view, reused, _ = delta(turns[1:], original)
    assert reused == set(range(499))
    assert [(i, t["content"]) for i, t in enumerate(view) if t["content"]] == [
        (499, "Observation 500.")]
    compacted = [turns[4], turns[3], turns[500], {"role": "user", "content": "Revised."}]
    _, view, reused, _ = delta(compacted, moved)
    assert reused == {0, 1, 2} and view[3]["content"] == "Revised."
    assert delta([turns[1], turns[1]], moved)[2] == {0}
    assert delta([{**turns[1], "source_ref": "other"}], moved)[2] == set()


def test_incremental_only_repeated_mechanical_poll_is_collapsed():
    from tortoise.extraction_checkpoint import delta

    messages = ["Build failed.", "Waiting for CI.", "Waiting for CI.",
                "Build failed on packaging.", "Retrying CI.", "Retrying CI.",
                "Retrying CI with 24 workers.", "Retrying CI with 24 workers.",
                "Correction: use 28 workers.", "We decided to wait.", "CI passed."]
    turns = [{"role": "assistant", "content": text} for text in messages]
    turns.extend([{"role": "user", "content": "Waiting for CI."}] * 2)
    _, view, _, skipped = delta(turns, [])
    assert skipped == {2, 5}
    assert [t for t in view if t["content"]] == [t for i, t in enumerate(turns) if i not in skipped]


def test_incremental_pending_survives_old_replay(sdk):
    from tortoise.extraction_checkpoint import Busy, Work, delete_session

    def open_work():
        return Work(sdk, "interleaved", 0)

    work = open_work()
    try:
        with pytest.raises(Busy):
            open_work()
        with pytest.raises(Busy):
            delete_session(sdk, "interleaved", lambda: pytest.fail("erased during capture"))
        work.plan(CONV[:1], False, None)
        work.begin()
        work.commit()
    finally:
        work.store.close()
    work = open_work()
    try:
        work.plan(CONV, True, "v2")
        work.begin()
        work.stage("s1", ["first"], lambda: "completed", {"prompt_tokens": 12})
    finally:
        work.store.close()
    work = open_work()
    try:
        work.plan(CONV[:1], True, "v2")
        assert work.complete and not work.continuation
    finally:
        work.store.close()
    work = open_work()
    try:
        work.plan(CONV, True, "v2")
        assert work.stage("s1", ["first"], lambda: pytest.fail("repeated"), {}) == "completed"
        assert work.stats["reused_tokens"] == 12
    finally:
        work.store.close()


@pytest.mark.parametrize("change", ["prepend", "reorder", "shorten"])
def test_incremental_old_receipt_cannot_roll_back_newer_turns(sdk, change):
    first = [{"role": "user", "content": "Each crate holds 24 jars."}]
    revised = [{"role": "user", "content": "Each crate now holds 28 jars."}, *first]
    if change == "reorder":
        first = revised[::-1]
    elif change == "shorten":
        first, revised = revised, first
    for turns in (first, revised):
        assert sdk._capture_session(turns, session_id="delayed")["ok"]
    from tortoise.extraction_checkpoint import Work

    repeat = Work(sdk, "delayed", 0)
    try:
        repeat.plan(revised, True, "v2")
        assert repeat.identical and not repeat.reframe
    finally:
        repeat.store.close()
    replay = sdk._capture_session(first, session_id="delayed")
    assert replay["extraction_mode"] == "replayed"
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Session {id:'delayed'})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
        "RETURN t.content ORDER BY t.id").result_set
    assert [text for (text,) in rows] == ["[user] " + t["content"] for t in revised]


def test_incremental_replay_returns_carry_the_hosted_fold_keys(sdk):
    """A checkpoint replay return carries the #17698 hosted receipt keys.

    The hosted cache-fold denial arm and the deferred-lane arm read
    `session_merged` and `session_recorded` on every writer return. A reduced
    replay return raises `KeyError: 'session_merged'` on a delayed replay under
    the denial (#16215 x #17698).
    """
    import tortoise.extraction_checkpoint as checkpoint
    from tortoise.sdk import _write_session_and_turns

    first = [{"role": "user", "content": "Each crate holds 24 jars."}]
    grown = [*first, {"role": "user", "content": "Each crate now holds 28 jars."}]
    assert sdk._capture_session(first, session_id="fold-keys")["ok"]
    assert sdk._capture_session(grown, session_id="fold-keys")["ok"]

    work = checkpoint.Work(sdk, "fold-keys", 0)
    token = checkpoint._active.set(work)
    try:
        work.plan(first, True, "v2")
        assert work.obsolete
        result = _write_session_and_turns(
            sdk._get_proj(), sdk, "fold-keys", first,
            now="2026-12-29T00:00:00+00:00")
        assert result["session_recorded"] is False
        assert result["session_merged"] is False
        assert result["prior_turns_held"] is None
        assert result["turn_texts"] == []
    finally:
        checkpoint._active.reset(token)
        work.store.close()


@pytest.mark.parametrize("shift", [0, 1])
def test_incremental_larger_success_retires_failed_subset(sdk, shift):
    from tortoise.extraction_checkpoint import Work

    for n in (1, 2, 3, 2):
        work = Work(sdk, "superseded", 0)
        try:
            work.plan(CONV[shift:] if n == 3 else CONV[:n], n > 1, "v2")
            if work.complete:
                assert n == 2 and work.obsolete and not work.reframe
                assert not work.data[work.scope]["pending"]
                return
            work.begin()
            if n != 2:
                work.commit()
        finally:
            work.store.close()
    pytest.fail("failed subset was not retired")


def test_incremental_superseded_partial_retry_cannot_sweep(sdk):
    from tortoise.extraction_checkpoint import Superseded, Work

    for turns in (CONV[:1], CONV, CONV[1:2]):
        work = Work(sdk, "partial", 0)
        try:
            work.plan(turns, turns != CONV[:1], "v2")
            work.begin()
            if turns != CONV:
                work.commit()
        finally:
            work.store.close()
    work = Work(sdk, "partial", 0)
    try:
        with pytest.raises(Superseded):
            work.plan(CONV, True, "v2")
    finally:
        work.store.close()


def test_incremental_failed_prior_does_not_revive_stale_window(sdk):
    from tortoise.extraction_checkpoint import Work

    for label, plan in (("first", lambda w, t: w.plan(t, False, None)),
                        ("failed", lambda w, t: w.plan(t, True, "v2"))):
        work = Work(sdk, "stale-failed", 0)
        try:
            plan(work, CONV[:1] if label == "first" else CONV)
            work.begin()
            if label == "first":
                work.commit()
        finally:
            work.store.close()

    stale = Work(sdk, "stale-failed", 0)
    try:
        stale.plan(CONV[:1], True, "v2", failed_prior=True)
        assert stale.obsolete and stale.complete and not stale.continuation
    finally:
        stale.store.close()
    retry = Work(sdk, "stale-failed", 0)
    try:
        retry.plan(CONV, True, "v2", failed_prior=True, prior_capture_ok=False)
        assert retry.pending is not None and retry.continuation
    finally:
        retry.store.close()


def test_incremental_failed_prior_reextracts_current_window(sdk):
    from tortoise.extraction_checkpoint import Work

    work = Work(sdk, "failed-current", 0)
    try:
        work.plan(CONV[:1], False, None)
        work.begin()
        work.commit()
    finally:
        work.store.close()
    retry = Work(sdk, "failed-current", 0)
    try:
        view = retry.plan(CONV[:1], True, "v2", failed_prior=True)
        assert not retry.complete and retry.continuation
        assert [t["content"] for t in view] == [CONV[0]["content"]]
    finally:
        retry.store.close()


def test_incremental_checkpoint_save_failure_does_not_fail_capture(sdk, monkeypatch):
    from tortoise.extraction_checkpoint import Store, Work

    def fail(*args):
        raise OSError("record unavailable")

    monkeypatch.setattr(Store, "update", fail)
    work = Work(sdk, "save-fail", 0)
    try:
        work.plan(CONV[:1], False, None)
        work.begin()
        work.commit()
    finally:
        work.store.close()


@pytest.mark.parametrize("fault", ["acquire", "update"])
def test_incremental_delete_requires_checkpoint_erasure(sdk, monkeypatch, fault):
    from tortoise.extraction_checkpoint import Store, delete_session

    def fail(*args):
        raise OSError("record unavailable")

    monkeypatch.setattr(Store, fault, fail)
    with pytest.raises(OSError):
        delete_session(sdk, "unavailable", lambda: pytest.fail("unsafe delete"))


def test_incremental_existing_success_without_receipt(sdk, monkeypatch):
    from tortoise import extraction_checkpoint
    from tortoise import extractor_v2 as ev2

    sid = "upgrade"
    assert sdk._capture_session(CONV[:1], session_id=sid)["ok"]
    extraction_checkpoint.Store(sdk, sid).discard_session()
    seen = []
    extract = ev2.extract_session_v2

    def capture(model, turns, **kwargs):
        seen.append([t["content"] for t in turns])
        return extract(model, turns, **kwargs)

    monkeypatch.setattr(ev2, "extract_session_v2", capture)
    assert sdk._capture_session(CONV[:1], session_id=sid)["extraction_mode"] == "replayed"
    sdk._capture_session(CONV, session_id=sid)
    assert seen == [["", CONV[1]["content"], CONV[2]["content"]]]
    assert sdk._capture_session(CONV[:1], session_id=sid)["extraction_mode"] == "replayed"
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Session {id:'upgrade'})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
        "RETURN t.content ORDER BY t.id").result_set
    assert [text for (text,) in rows] == [f"[{t['role']}] {t['content']}" for t in CONV]
    assert len(seen) == 1

def test_hosted_backfill_retries_only_stored_failures(consent_client, monkeypatch):
    import asyncio

    from tortoise import metering, quota
    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    key = "session_capture_last_error_claude"
    original = TortoiseSDK._extract_session_v2
    charged = []
    write_ops = []
    ingest = []
    real_ingest = quota.commit_ingest_admit

    def ledger(org_id, **kwargs):
        charged.append((org_id, kwargs["tokens_in"]))

    def write_op(org_id, *args, **kwargs):
        write_ops.append(org_id)

    def ingest_admit(org_id, nbytes):
        ingest.append(org_id)
        return real_ingest(org_id, nbytes)

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    def succeed(*args, **kwargs):
        points, meta = original(*args, **kwargs)
        meta["stats"]["llm"] = {"calls": 1, "prompt_tokens": 23}
        return points, meta

    def turns():
        return graph.query(
            "MATCH (s:Session)-[:CONTAINS]->(p:Point {pointKind:'event'}) "
            "RETURN s.id, p.id, p.content ORDER BY p.id").result_set

    def recover(sid, **options):
        return asyncio.run(recover_session(org, sid, **options))

    analytics = []
    journal = []
    real_emit = TortoiseSDK._emit_event

    async def record_analytics(org_id, event_name, *args, **kwargs):
        analytics.append(event_name)

    def record_emit(self, type_, *args, **kwargs):
        if type_ == "SessionRecorded" and "capture_ok" in kwargs:
            journal.append(kwargs["capture_ok"])
        return real_emit(self, type_, *args, **kwargs)

    monkeypatch.setattr(_ha, "_emit_analytics_off_loop", record_analytics)
    monkeypatch.setattr(TortoiseSDK, "_emit_event", record_emit)
    monkeypatch.setattr(metering, "record_capture_usage", ledger)
    monkeypatch.setattr(metering, "record_write_ops", write_op)
    monkeypatch.setattr(quota, "commit_ingest_admit", ingest_admit)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    for sid in ("failed", "orphan"):
        response = consent_client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid, "harness": "claude"})
        assert response.status_code == 200, response.text
        assert response.json()["errors"]
    graph.query("MATCH (s:Session {id:'orphan'}) SET s.capture_ok=null, s.capture_extractor=null")
    newer = _state()[key]
    assert newer and charged == [(org["org_id"], 17)] * 2
    before_turns = turns()
    assert len(before_turns) == 2 * len(_CONV)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)
    assert recover("failed") == "eligible"
    assert recover("orphan") == "unconfirmed"
    assert recover("orphan", confirmed_server_fault=True) == "eligible"
    assert recover("missing", execute=True, confirmed_server_fault=True) == "missing"
    assert _state()[key] == newer
    assert graph.query(
        "MATCH (s:Session) RETURN s.id, s.capture_ok, s.capture_extractor ORDER BY s.id"
    ).result_set == [["failed", False, "v2"], ["orphan", None, None]]
    assert not graph.query("MATCH (p:Point) WHERE p.pointKind <> 'event' RETURN p").result_set

    def no_rewrite(*args, **kwargs):
        pytest.fail("recovery must not rewrite or truncate stored turns")

    def snapshot(sid):
        return graph.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
            "WHERE p.pointKind <> 'event' RETURN s.capture_ok, count(p)",
            params={"sid": sid}).result_set

    monkeypatch.setattr(_ha, "_write_session_and_turns", no_rewrite)
    write_ops_before = len(write_ops)
    ingest_before = len(ingest)
    receipt_before = _state()["session_capture_receipt_claude"]
    analytics_before = analytics.count("capture_cost")
    journal_before = len(journal)
    for sid in ("failed", "orphan"):
        assert recover(sid, execute=True, confirmed_server_fault=True) == "recovered"
        assert _state()[key] == (newer if sid == "failed" else None)
        before = snapshot(sid)
        assert before and before[0][0] and before[0][1] > 0
        assert recover(sid, execute=True, confirmed_server_fault=True) == "succeeded"
        assert snapshot(sid) == before
    assert charged == [(org["org_id"], 17)] * 2
    # Recovery charges neither the customer write-op nor ingest window (#17739).
    assert len(write_ops) == write_ops_before
    assert len(ingest) == ingest_before
    # Recovery keeps the original capture receipt (no harness reactivation) and
    # still records analytics plus the terminal journal carrier. The repeat's
    # reconcile re-asserts that carrier (idempotent, no second extraction).
    assert _state()["session_capture_receipt_claude"] == receipt_before
    assert analytics.count("capture_cost") >= analytics_before + 2
    assert journal[journal_before:] == [True, True, True, True]
    assert turns() == before_turns


def test_backfill_respects_org_and_original_intent(consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    other = dict(org, org_id="other-recovery-team")
    _provision_team(other["org_id"])
    _ha._update_onboarding_state(org["org_id"], capture_extract=False)
    response = consent_client.post("/v1/sessions", json={
        "session_id": "saved", "conversation": _CONV, "harness": "claude"})
    assert response.status_code == 200
    _ha._update_onboarding_state(org["org_id"], capture_extract=True)

    def recover(team):
        return asyncio.run(recover_session(
            team, "saved", execute=True, confirmed_server_fault=True))

    def unexpected(*args, **kwargs):
        pytest.fail("ineligible sessions must never reach extraction")

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", unexpected)
    assert recover(other) == "missing"
    assert recover(org) == "ineligible"
    assert _session_count(other["org_id"]) == 0
    graph = _graph().g
    for lane in ("none", "m2"):
        graph.query("MATCH (s:Session {id:'saved'}) SET s.capture_extractor=$lane",
                    params={"lane": lane})
        assert recover(org) == "ineligible"
    graph.query("MATCH (s:Session {id:'saved'}) SET s.capture_extractor='v2', "
                "s.capture_extraction_phase='extracting'")
    assert recover(org) == "busy"
    graph.query("MATCH (s:Session {id:'saved'}) SET s.capture_extraction_phase=null, "
                "s.turn_max_index=99")
    assert recover(org) == "incomplete"
    # An interrupted commit can have a source link before CONTAINS is attached.
    graph.query("MATCH (s:Session {id:'saved'}) SET s.turn_max_index=s.turn_count-1 "
                "MERGE (src:Source {url:'session:saved'}) "
                "CREATE (:Point {id:'partial', pointKind:'statement'})-[:extractedFrom]->(src)")
    assert recover(org) == "derived"


def test_backfill_job_scopes_record_and_matches_legacy_reference(consent_client, monkeypatch):
    import asyncio
    import sqlite3

    from tortoise import capture_backfill as job
    from tortoise import record_read

    oid = _CONSENT_TEAM["org_id"]
    gid = "g_0123456789abcdef"
    namespace = _ha._data_graph_name(_CONSENT_TEAM)
    _ha._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (:Graph {id:$gid, org_id:$org, namespace:$ns, kind:'default', status:'active'})",
        params={"gid": gid, "org": oid, "ns": namespace})
    graph = _graph().g
    graph.query("CREATE (:Session {id:'lost', turn_count:2, turn_max_index:1, harness:'pi'})")
    key = "session_capture_last_error_pi"
    ref = "err_0123456789ab"
    _ha._record_capture_last_error(oid, "pi", f"failure (ref: {ref})")

    async def limits(org_id):
        assert org_id == oid
        return {"max_points": 100000, "max_sessions": None, "tier": "free"}

    def run(target=oid, **kwargs):
        return asyncio.run(job.run_job(
            org_id=target, graph_id=gid, session_id="lost",
            confirmed_server_fault=True, **kwargs))

    monkeypatch.setattr(_ha, "_resolve_org_limits_off_loop", limits)
    assert run("foreign-org", execute=True) == "unscoped"
    assert run() == "incomplete"
    tenant = (oid, gid)
    turns = [record_read.Turn("lost_t0", 0, "[user] We decided to use a blue theme.")]

    def read(conn, *, org_id, graph_id, session_id, turn_max_index):
        assert (org_id, graph_id, session_id, turn_max_index) == (*tenant, "lost", 1)
        return record_read.TurnAnswer(answered=len(turns) == 2, turns=tuple(turns))

    monkeypatch.setattr(_ha, "_record_tenant_for_read", lambda org: tenant)
    monkeypatch.setattr(_ha, "_resolve_record_tenant", lambda org: tenant)
    # Execute the actual eligibility SQL. Source identifiers and URLs differ.
    class Cursor(sqlite3.Cursor):
        def execute(self, query, params=()):
            return super().execute(query.replace("%s", "?"), params)

    class Record(sqlite3.Connection):
        def cursor(self):
            return super().cursor(Cursor)

    def open_record():
        db = sqlite3.connect(":memory:", factory=Record)
        db.executescript("""
            ATTACH DATABASE ':memory:' AS public;
            CREATE TABLE public.session(org_id, graph_id, node_key, capture_ok, capture_extractor);
            CREATE TABLE public.point(org_id, graph_id, node_key, point_kind);
            CREATE TABLE public.relation(org_id, graph_id, src_label, src_key, rel_type, tgt_label, tgt_key);
            CREATE TABLE public.source(org_id, graph_id, node_key, url);
            CREATE TABLE public.event(org_id, graph_id, session_id, event_kind);
        """)
        db.execute("INSERT INTO public.source VALUES (?, ?, 'src_1234', 'session:lost')", tenant)
        db.execute("INSERT INTO public.relation VALUES "
                   "(?, ?, 'Point', 'p', 'extractedFrom', 'Source', 'src_1234')",
                   (oid, link_graph))
        return db

    link_graph = gid
    monkeypatch.setattr(_ha, "_open_record", open_record)
    monkeypatch.setattr(record_read, "session_turns", read)
    assert run() == "derived"
    link_graph = "other-graph"
    assert run() == "incomplete"
    turns.append(record_read.Turn("lost_t1", 1, "[assistant] I will update the theme."))
    assert run() == "eligible"
    # A record row above the live id-space end is residue; it must not block.
    turns.append(record_read.Turn("lost_t2", 2, "[user] stale residue"))
    assert run() == "eligible"
    turns.pop()
    # A parked terminal intake row is not live work; a queued row still blocks.
    graph.query("CREATE (:CaptureIntake {item_id:'i1', org_id:$oid, graph_id:$gid, "
                "session_id:'lost', state:'failed'})", params={"oid": oid, "gid": gid})
    assert run() == "eligible"
    graph.query("MATCH (i:CaptureIntake {item_id:'i1'}) SET i.state='queued'")
    assert run() == "busy"
    graph.query("MATCH (i:CaptureIntake {item_id:'i1'}) DETACH DELETE i")
    # Off the control plane (declared single-tenant env pair) resolution is None;
    # the read still names the env pair and recovery must not refuse it.
    monkeypatch.setattr(_ha, "_resolve_record_tenant", lambda org: None)
    assert run() == "eligible"
    monkeypatch.setattr(_ha, "_resolve_record_tenant", lambda org: tenant)
    assert run(execute=True, legacy_error_ref=ref) == "recovered"
    assert _state()[key] is None
    assert run(execute=True) == "succeeded"
    assert graph.query(
        "MATCH (e:Event {sessionId:'lost', eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set == [[1]]


def test_backfill_maps_admission_refusals_and_journal_failure(consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    def succeed(*args, **kwargs):
        return original(*args, **kwargs)

    def recover(sid, **options):
        return asyncio.run(recover_session(org, sid, **options))

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "gated", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)

    # A same-session in-flight slot refusal maps to `busy`.
    def in_flight(*args, **kwargs):
        raise _ha.HTTPException(
            status_code=409, detail=_ha._capture_session_in_flight_body())

    with monkeypatch.context() as m:
        m.setattr(_ha, "_reserve_capture_slot", in_flight)
        assert recover("gated", execute=True, confirmed_server_fault=True) == "busy"

    # The recovery admission recheck race maps to `ineligible`.
    async def ineligible(*args, **kwargs):
        raise _ha._RecoveryIneligible("session no longer eligible for recovery")

    with monkeypatch.context() as m:
        m.setattr(_ha, "_capture_session_impl", ineligible)
        assert recover("gated", execute=True, confirmed_server_fault=True) == "ineligible"

    # A journal emit failure after the terminal write returns `failed`, not a raise.
    real_emit = TortoiseSDK._emit_event

    def emit_fail(self, type_, *args, **kwargs):
        if type_ == "SessionRecorded" and "capture_ok" in kwargs:
            raise RuntimeError("journal down")
        return real_emit(self, type_, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(TortoiseSDK, "_emit_event", emit_fail)
        assert recover("gated", execute=True, confirmed_server_fault=True) == "failed"
    assert graph.query(
        "MATCH (s:Session {id:'gated'}) RETURN s.capture_ok").result_set == [[True]]
    assert recover("gated", execute=True, confirmed_server_fault=True) == "succeeded"
    # The repeat clears the error owned by this session after the failed attempt.
    assert _state()["session_capture_last_error_claude"] is None

    # A record-refused terminal emit returns False without raising -> failed.
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "gated2", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)

    def emit_false(self, type_, *args, **kwargs):
        if type_ == "SessionRecorded" and "capture_ok" in kwargs:
            return False
        return real_emit(self, type_, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(TortoiseSDK, "_emit_event", emit_false)
        assert recover("gated2", execute=True, confirmed_server_fault=True) == "failed"
    assert graph.query(
        "MATCH (s:Session {id:'gated2'}) RETURN s.capture_ok").result_set == [[True]]
    # A retry must not report success (or clear the owned error) while the
    # journal still refuses the terminal carrier: the graph alone is not
    # durability.
    with monkeypatch.context() as m:
        m.setattr(TortoiseSDK, "_emit_event", emit_false)
        assert recover("gated2", execute=True, confirmed_server_fault=True) == "failed"
    assert _state()["session_capture_last_error_claude"] is not None
    # Once the journal takes the carrier again the retry reconciles it without
    # a second extraction and then clears the error it owns.
    assert recover("gated2", execute=True, confirmed_server_fault=True) == "succeeded"
    assert _state()["session_capture_last_error_claude"] is None

    # A missing provenance Event after extraction reports `failed` on both the
    # recovery and a repeat (never `recovered` / `succeeded`).
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "gated3", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)
    # Simulate a stored session whose original provenance was never minted.
    graph.query("MATCH (e:Event {sessionId:'gated3'}) DETACH DELETE e")
    graph.query("MATCH (s:Source {url:'session:gated3'}) DETACH DELETE s")
    real_create = TortoiseSDK._create_event

    def create_fail(self, type_, *args, **kwargs):
        if type_ == "session_gated3":
            raise RuntimeError("event down")
        return real_create(self, type_, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(TortoiseSDK, "_create_event", create_fail)
        assert recover("gated3", execute=True, confirmed_server_fault=True) == "failed"
    assert graph.query(
        "MATCH (e:Event {sessionId:'gated3', eventKind:'sessionCaptured'}) "
        "RETURN count(e)").result_set == [[0]]
    assert recover("gated3", execute=True, confirmed_server_fault=True) == "failed"


def test_backfill_reconcile_requires_the_armed_record_to_land(monkeypatch):
    """A retry whose armed record refuses the terminal row is not reconciled.

    The journal append arm returns `True` for its own line, so a retry that
    reads only that return reports `succeeded` and clears the owned error while
    the armed record still refuses the terminal outcome (#17739 review R3).
    """
    from types import SimpleNamespace

    from tortoise import capture_backfill, record_writer

    monkeypatch.setattr(capture_backfill, "_provenance_ok",
                        lambda api, proj, sid: True)
    applied = record_writer.RecordWrite(
        outcome=record_writer.RecordWriteOutcome.APPLIED, statements=1)
    refused = record_writer._refused("plan_refused", None)
    candidate = {"status": "succeeded", "capture_ok": True,
                 "capture_extractor": "v2"}

    def armed(outcome):
        def emit(type_, **kwargs):
            sink = kwargs.get("record_sink")
            assert sink is not None
            sink.append(outcome)
            return True
        return SimpleNamespace(_emit_event=emit,
                               _pg_record_scope=lambda: ("org", "graph"))

    assert capture_backfill._reconcile_succeeded(
        None, armed(refused), None, "sid", candidate, True) is False
    assert capture_backfill._reconcile_succeeded(
        None, armed(applied), None, "sid", candidate, True) is True
    # Unarmed record: the emit's own return is the only durable-store signal.
    unarmed = SimpleNamespace(_emit_event=lambda type_, **kw: True,
                              _pg_record_scope=lambda: None)
    assert capture_backfill._reconcile_succeeded(
        None, unarmed, None, "sid", candidate, True) is True
    unarmed_false = SimpleNamespace(_emit_event=lambda type_, **kw: False,
                                    _pg_record_scope=lambda: None)
    assert capture_backfill._reconcile_succeeded(
        None, unarmed_false, None, "sid", candidate, True) is False


def test_capture_outcome_keeps_newer_error_and_refusal_clears_owner(consent_client, monkeypatch):
    import asyncio
    import hashlib

    org = dict(_CONSENT_TEAM)
    org_id = org["org_id"]
    key = "session_capture_last_error_claude"
    owner_key = "_capture_error_owner_claude"
    _ha._record_capture_last_error(org_id, "claude", "first failure")
    original = TortoiseSDK._extract_session_v2

    def newer_during_extraction(*args, **kwargs):
        _ha._record_capture_last_error(org_id, "claude", "concurrent newer error")
        return original(*args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", newer_during_extraction)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "race", "harness": "claude"})
    assert response.status_code == 200, response.text
    assert _state()[key] == "concurrent newer error"

    # A refusal overwrites the detail and drops the recovery-owned marker.
    asyncio.run(_ha._record_capture_error_outcome(org, "race", "claude", "owned failure"))
    owner = hashlib.sha256(
        _ha._capture_session_key(org, "race").encode()).hexdigest()
    assert _ha._read_onboarding_state(org_id)[owner_key] == owner
    _ha._record_capture_last_error(org_id, "claude", "refusal text")
    assert _ha._read_onboarding_state(org_id).get(owner_key) is None
    assert _state()[key] == "refusal text"

    # Identical sanitized text from a different owner is still a new failure.
    owner_a = hashlib.sha256(
        _ha._capture_session_key(org, "owner-a").encode()).hexdigest()
    owner_b = hashlib.sha256(
        _ha._capture_session_key(org, "owner-b").encode()).hexdigest()

    def seed_owner(owner):
        _ha._mutate_jsonb_state_cas(
            org_id, lambda st: st.update({key: "same failure", owner_key: owner}),
            describe="test seed")

    seed_owner(owner_a)

    def same_text_newer(*args, **kwargs):
        seed_owner(owner_b)
        return original(*args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", same_text_newer)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "same-text", "harness": "claude"})
    assert response.status_code == 200, response.text
    assert _ha._read_onboarding_state(org_id)[key] == "same failure"
    assert _ha._read_onboarding_state(org_id)[owner_key] == owner_b

    # A refusal with the same text and no owner marker is still a newer write.
    _ha._record_capture_last_error(org_id, "claude", "same quota")

    def same_refusal(*args, **kwargs):
        _ha._record_capture_last_error(org_id, "claude", "same quota")
        return original(*args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", same_refusal)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "same-refusal", "harness": "claude"})
    assert response.status_code == 200, response.text
    assert _state()[key] == "same quota"


def test_backfill_recovery_reports_integer_redaction_count(consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2

    def succeed(*args, **kwargs):
        return original(*args, **kwargs)

    # Seed a stored-but-failed session whose raw turn still carries a credential.
    graph.query(
        "MERGE (s:Session {id:'secret-rec'}) "
        "SET s.capture_ok=false, s.capture_extractor='v2', s.turn_count=1, "
        "    s.turn_max_index=0, s.harness='claude' "
        "MERGE (p:Point {id:'secret-rec_t0'}) "
        "SET p.pointKind='event', p.content=$content "
        "MERGE (s)-[:CONTAINS]->(p)",
        params={"content": "[user] key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " here"})

    seen = []
    real_warning = _ha._capture_redaction_warning

    def record_warning(count):
        seen.append(count)
        return real_warning(count)

    monkeypatch.setattr(_ha, "_capture_redaction_warning", record_warning)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)
    assert asyncio.run(recover_session(
        org, "secret-rec", execute=True, confirmed_server_fault=True)) == "recovered"
    assert seen == [1], seen
    assert all(type(count) is int for count in seen)


def test_backfill_recovery_does_not_reclip_stored_turns(consent_client, monkeypatch):
    import asyncio

    import tortoise.sdk as sdk_mod
    from tortoise.capture_backfill import recover_session
    from tortoise.sdk import _CAPTURE_TURN_CAP

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2
    seen = []

    def capture(*args, **kwargs):
        seen.append([dict(turn) for turn in args[1]])
        return original(*args, **kwargs)

    # Every transcript the recovery derives (extractor, Source, quota estimate)
    # is built from the windowed view, so an unclipped transcript proves the
    # `clip_content` forward survived inside those helpers too.
    transcripts = []
    real_transcript = sdk_mod._session_llm_transcript

    def transcript_spy(conversation, *args, **kwargs):
        built = real_transcript(conversation, *args, **kwargs)
        transcripts.append(built[0])
        return built

    # The v2 pipeline receives the extractor's own windowed view, so what
    # reaches `extract_session_v2` proves the internal `clip_content` forward.
    from tortoise import extractor_v2

    extractor_inputs = []
    real_v2 = extractor_v2.extract_session_v2

    def v2_spy(model, conversation, *args, **kwargs):
        extractor_inputs.append([dict(turn) for turn in conversation])
        return real_v2(model, conversation, *args, **kwargs)

    # A stored turn redaction markup pushed past the window cap, plus a stored
    # body whose leading whitespace the serving inverse would strip.
    long_body = "A" * (_CAPTURE_TURN_CAP + 3)
    graph.query(
        "MERGE (s:Session {id:'grown'}) "
        "SET s.capture_ok=false, s.capture_extractor='v2', s.turn_count=2, "
        "    s.turn_max_index=1, s.harness='claude' "
        "MERGE (p0:Point {id:'grown_t0'}) "
        "SET p0.pointKind='event', p0.content=$c0 "
        "MERGE (p1:Point {id:'grown_t1'}) "
        "SET p1.pointKind='event', p1.content=$c1 "
        "MERGE (s)-[:CONTAINS]->(p0) MERGE (s)-[:CONTAINS]->(p1)",
        params={"c0": "[user] " + long_body,
                "c1": "[assistant]   lead and trail  "})
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", capture)
    monkeypatch.setattr(sdk_mod, "_session_llm_transcript", transcript_spy)
    monkeypatch.setattr(extractor_v2, "extract_session_v2", v2_spy)
    assert asyncio.run(recover_session(
        org, "grown", execute=True, confirmed_server_fault=True)) == "recovered"
    assert seen and seen[0][0]["content"] == long_body
    assert seen[0][0]["content"].endswith("A")
    assert seen[0][1]["content"] == "  lead and trail  "
    assert transcripts
    assert all("truncated:" not in t for t in transcripts)
    assert any(long_body in t and "lead and trail" in t for t in transcripts)
    assert extractor_inputs
    assert extractor_inputs[0][0]["content"] == long_body
    assert extractor_inputs[0][1]["content"] == "  lead and trail  "


def test_backfill_recovery_keeps_stored_role_past_the_cap(
        consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session
    from tortoise.sdk import _CAPTURE_TURN_CAP

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2
    seen = []

    def capture(*args, **kwargs):
        seen.append([dict(turn) for turn in args[1]])
        return original(*args, **kwargs)

    # Redaction markup grew the stored role past the window cap; recovery must
    # re-extract the stored role whole, exactly as it keeps the stored body.
    from tortoise import extractor_v2

    extractor_roles = []
    real_v2 = extractor_v2.extract_session_v2

    def v2_spy(model, conversation, *args, **kwargs):
        extractor_roles.append(conversation[0]["role"])
        return real_v2(model, conversation, *args, **kwargs)

    long_role = "r" * (_CAPTURE_TURN_CAP + 8)
    graph.query(
        "MERGE (s:Session {id:'longrole'}) "
        "SET s.capture_ok=false, s.capture_extractor='v2', s.turn_count=1, "
        "    s.turn_max_index=0, s.harness='claude' "
        "MERGE (p:Point {id:'longrole_t0'}) "
        "SET p.pointKind='event', p.content=$c0 "
        "MERGE (s)-[:CONTAINS]->(p)",
        params={"c0": "[" + long_role + "] body TAIL"})
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", capture)
    monkeypatch.setattr(extractor_v2, "extract_session_v2", v2_spy)
    assert asyncio.run(recover_session(
        org, "longrole", execute=True, confirmed_server_fault=True)) == "recovered"
    assert seen and seen[0][0]["role"] == long_role
    assert extractor_roles and extractor_roles[0] == long_role


def test_recovery_terminal_session_record_requires_the_live_session_row():
    """A delete ordered ahead of a recovery outcome wins in the record too.

    `recovery_terminal` records the outcome of an EXISTING Session, so the
    binding must prove the live `public.session` row still exists; an ordinary
    capture creates that row and must not be gated on it (#17739 review R3).
    """
    from tortoise.record_projection import _session_binding_plan

    def plan(record):
        statements, _gate = _session_binding_plan(
            "org-1", "graph-1", record, 5)
        return statements, " ".join(statement.sql for statement in statements)

    record = {"type": "SessionRecorded", "id": "s1", "capture_ok": True}
    recovery_statements, recovery = plan({**record, "recovery_terminal": True})
    _ordinary_statements, ordinary = plan(record)
    guard = "EXISTS (SELECT 1 FROM public.session s"
    assert guard in recovery
    assert guard not in ordinary
    assert any(tuple(stmt.params[-3:]) == ("org-1", "graph-1", "s1")
               for stmt in recovery_statements)


def test_backfill_recovery_runs_delete_race_sweep_and_keeps_receipt(
        consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "raced", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    receipt = _state()["session_capture_receipt_claude"]

    def delete_after_extract(*args, **kwargs):
        result = original(*args, **kwargs)
        graph.query("MATCH (s:Session {id:'raced'}) DETACH DELETE s")
        return result

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", delete_after_extract)
    calls = []
    real_off_loop = _ha._run_off_loop_fail_open

    async def record_off_loop(fn, *args, **kwargs):
        calls.append(getattr(fn, "__name__", ""))
        return await real_off_loop(fn, *args, **kwargs)

    monkeypatch.setattr(_ha, "_run_off_loop_fail_open", record_off_loop)
    terminal = []
    real_emit = TortoiseSDK._emit_event

    def record_terminal(self, type_, *args, **kwargs):
        if type_ == "SessionRecorded" and "capture_ok" in kwargs:
            terminal.append(kwargs["capture_ok"])
        return real_emit(self, type_, *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_emit_event", record_terminal)
    assert asyncio.run(recover_session(
        org, "raced", execute=True, confirmed_server_fault=True)) == "failed"
    assert "_sweep_orphaned_writes" in calls, calls
    assert _state()["session_capture_receipt_claude"] == receipt
    # The Session was deleted mid-flight: the terminal SET matched nothing, so
    # no terminal journal carrier may follow the delete (a rebuild would
    # re-create the deleted Session from it).
    assert terminal == [], terminal
    assert graph.query(
        "MATCH (s:Session {id:'raced'}) RETURN count(s)").result_set == [[0]]


def test_backfill_recovery_sweep_keeps_another_sessions_point(
        consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "raced-b", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    # A Point an EARLIER session owns; the failed session's re-extraction folds
    # onto it (dedup) rather than minting it.
    graph.query(
        "MERGE (p:Point {id:'shared-p'}) SET p.pointKind='statement', "
        "    p.content='shared', p.eventId='ev_prior', p.source_session='owner-a'")

    def dedup_then_delete(*args, **kwargs):
        graph.query("MATCH (s:Session {id:'raced-b'}) DETACH DELETE s")
        return ([{"id": "shared-p", "dedup": "content_hash_hit",
                  "pointKind": "statement", "content": "shared"}],
                {"mode": "v2", "errors": [], "warnings": [],
                 "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}})

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", dedup_then_delete)
    assert asyncio.run(recover_session(
        org, "raced-b", execute=True, confirmed_server_fault=True)) == "failed"
    assert graph.query(
        "MATCH (p:Point {id:'shared-p'}) RETURN count(p)").result_set == [[1]]


def test_backfill_recovery_requires_point_provenance(
        consent_client, monkeypatch):
    import asyncio

    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    graph = _graph().g
    original = TortoiseSDK._extract_session_v2

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    def succeed(*args, **kwargs):
        return original(*args, **kwargs)

    def recover(sid, **options):
        return asyncio.run(recover_session(org, sid, **options))

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "unstamped", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)
    error = _state()["session_capture_last_error_claude"]

    # The provenance-stamp door silently does nothing: the Event and Source
    # still exist, but the extracted Points carry no eventId/source_session.
    with monkeypatch.context() as m:
        m.setattr(_ha, "_stamp_capture_provenance", lambda *a, **k: True)
        assert recover("unstamped", execute=True,
                       confirmed_server_fault=True) == "failed"
    assert graph.query(
        "MATCH (:Session {id:'unstamped'})-[:CONTAINS]->(p:Point) "
        "WHERE coalesce(p.is_episodic,false) <> true "
        "RETURN count(p)").result_set[0][0] > 0
    assert _state()["session_capture_last_error_claude"] == error


def test_backfill_recovery_retry_readback_fault_reports_failed(
        consent_client, monkeypatch):
    import asyncio

    from tortoise import capture_backfill
    from tortoise.capture_backfill import recover_session

    org = dict(_CONSENT_TEAM)
    original = TortoiseSDK._extract_session_v2

    def fail(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["provider failure"], "warnings": [],
                    "stats": {"llm": {"calls": 1, "prompt_tokens": 17}}}

    def succeed(*args, **kwargs):
        return original(*args, **kwargs)

    def recover(sid, **options):
        return asyncio.run(recover_session(org, sid, **options))

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", fail)
    response = consent_client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "readback", "harness": "claude"})
    assert response.status_code == 200 and response.json()["errors"]
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", succeed)
    assert recover("readback", execute=True,
                   confirmed_server_fault=True) == "recovered"
    error = _state()["session_capture_last_error_claude"]

    def offline(*args, **kwargs):
        raise RuntimeError("readback offline")

    with monkeypatch.context() as m:
        m.setattr(capture_backfill, "_provenance_ok", offline)
        assert recover("readback", execute=True,
                       confirmed_server_fault=True) == "failed"
    assert _state()["session_capture_last_error_claude"] == error
