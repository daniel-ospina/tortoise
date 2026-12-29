"""Session extraction semantics — LLM-default (#822, supersedes #312/#722).

LLM extraction is the DEFAULT (and only) capture extraction — the regex loop
was removed as a product path and the TORTOISE_SESSION_EXTRACTION mode knob is
gone. Semantics under test:
  - provider key configured (or TORTOISE_SESSION_LLM_MOCK=1 test seam)
    → capture runs the M2 LLM extractor, response extraction_mode == "llm"
  - no provider key → the capture STORES its turns and skips ONLY the LLM
    extraction, reporting extraction_mode == "no-provider" (#3892 owner
    ruling, byte-parity with sdk.capture_session)
  - provider availability reflects the keys the code actually consumes
    (ANTHROPIC_API_KEY excluded — #722)
"""
from __future__ import annotations

import os
import re
import tempfile

import pytest

from tests._http_fixtures import patched_tortoise_sdk
from tests._provider_env import pin_provider_routing_env, provider_key_envs


@pytest.fixture(autouse=True)
def _pinned_provider_routing_env(monkeypatch):
    """#3699: remove the AMBIENT provider-routing env for every test in this
    module (canonical derivation: `tests/_provider_env.py`).

    ``test_openai_only_key_v2_503_not_500`` asserts the fail-closed 503 detail
    NAMES the routing keys, but its hand-listed delenv pair omits
    ``TORTOISE_EXTRACTOR_PROVIDER`` and ``VENICE_API_KEY``: an ambient
    ``TORTOISE_EXTRACTOR_PROVIDER=openrouter`` makes the gate raise on the
    selector instead, and an ambient ``VENICE_API_KEY`` makes it not raise at
    all — the same false-red class #3699 filed on the SDK-path twin. A test
    that needs a provider still sets one explicitly.
    """
    pin_provider_routing_env(monkeypatch)


def _provider_available():
    from tortoise import hosted_api
    return hosted_api._llm_provider_available()


def test_provider_availability(monkeypatch, no_provider_keys):
    assert not _provider_available()
    # #722: ANTHROPIC_API_KEY is NOT a tortoise provider key — its presence
    # from unrelated host tooling must not fail the fail-closed gate open.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert not _provider_available()
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert _provider_available()


def test_provider_availability_mock_seam(monkeypatch, no_provider_keys):
    """TORTOISE_SESSION_LLM_MOCK=1 counts as configured (test seam)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    assert _provider_available()


def test_sdk_and_hosted_availability_agree(monkeypatch, no_provider_keys):
    """The hosted provider check and the SDK extractor builder must agree — a
    drift would attempt an extraction no extractor can serve (regression
    guard for #822).

    ``no_provider_keys`` (#3695/#5477) makes the "both false" leg hermetic:
    the two gates are compared against an EXPLICITLY empty provider env rather
    than whatever the box happens to export."""
    from tortoise.sdk import _build_session_llm_extractor

    def _extractor_present():
        return _build_session_llm_extractor() is not None

    # both false (no key, no seam)
    assert _provider_available() is False
    assert _extractor_present() is False
    # both true (real key)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    assert _provider_available() is True
    assert _extractor_present() is True
    # both true (mock seam)
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    assert _provider_available() is True
    assert _extractor_present() is True


def test_provider_key_parity_all_keys(monkeypatch):
    """#1197: EVERY key hosted_api._llm_provider_available() reports must
    actually build an extractor in sdk — and every key the check reports must
    be in the reported set. A drift fails the check wrongly (hosted
    available=True but sdk extractor=None → the capture ATTEMPTS an
    extraction nothing can serve: a partial write, then a 500/503)."""
    from tortoise import hosted_api
    from tortoise.sdk import _build_session_llm_extractor

    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MODEL", raising=False)
    for k in hosted_api._LLM_PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    assert not hosted_api._llm_provider_available()
    for k in hosted_api._LLM_PROVIDER_KEYS:
        monkeypatch.setenv(k, "sk-test-1197")
        try:
            assert hosted_api._llm_provider_available(), \
                f"{k} must be reported available by the hosted provider check"
            assert _build_session_llm_extractor() is not None, \
                f"{k} is reported available by the hosted check but sdk builds NO extractor"
        finally:
            monkeypatch.delenv(k)


def test_openrouter_model_shape_warning_helper():
    """PR #1220 review P2 c65: _session_llm_model_shape_warning flags ONLY
    openrouter models lacking <family>/<model>; all other providers and
    well-formed openrouter routes never warn (the 404-at-capture case)."""
    from tortoise.sdk import _session_llm_model_shape_warning

    # openrouter + bare model → warn (the 404-at-capture shape)
    w = _session_llm_model_shape_warning("openrouter:deepseek-chat", "openrouter")
    assert w and "<family>/<model>" in w and "404" in w
    # openrouter + well-formed family/model → no warn
    assert _session_llm_model_shape_warning("openrouter:deepseek/deepseek-chat", "openrouter") is None
    # openrouter default (unset spec) → deepseek/deepseek-chat → no warn
    assert _session_llm_model_shape_warning("", "openrouter") is None
    # non-openrouter providers use bare model ids — never warn
    assert _session_llm_model_shape_warning("deepseek:deepseek-chat", "deepseek") is None
    assert _session_llm_model_shape_warning("openai:gpt-4o-mini", "openai") is None
    assert _session_llm_model_shape_warning("gemini:gemini-2.0-flash", "gemini") is None


def test_sdk_priority_covers_all_registry_providers():
    """#1197 drift guard: every provider registered in ingest._PROVIDERS must
    be (a) in sdk._SESSION_LLM_PROVIDER_PRIORITY and (b) carry a key in
    hosted_api._LLM_PROVIDER_KEYS. Adding a provider without updating both
    fails the availability check OPEN (hosted says available, sdk builds
    None — a capture then attempts an extraction nothing can serve)."""
    from tortoise import hosted_api
    from tortoise.ingest import _PROVIDERS
    from tortoise.sdk import _SESSION_LLM_PROVIDER_PRIORITY

    for provider, (_url, key_env) in _PROVIDERS.items():
        assert provider in _SESSION_LLM_PROVIDER_PRIORITY, (
            f"provider {provider!r} registered in ingest._PROVIDERS but missing "
            f"from sdk._SESSION_LLM_PROVIDER_PRIORITY — the hosted provider "
            f"check would fail open for {key_env}"
        )
        assert key_env in hosted_api._LLM_PROVIDER_KEYS, (
            f"{key_env} (ingest provider {provider!r}) missing from "
            f"hosted_api._LLM_PROVIDER_KEYS — the gate would not see it"
        )


def test_every_priority_provider_has_a_default_model():
    """#8133 review: a provider in the PRIORITY tuple without a
    ``_SESSION_LLM_DEFAULT_MODELS`` entry raises ``KeyError`` on the first
    capture — not a gateway message, not a receipt.

    ``sdk._build_session_llm_extractor`` indexes the dict DIRECTLY
    (``model_id = _SESSION_LLM_DEFAULT_MODELS[provider]``, sdk.py:1136), so this
    is the one registration axis a missing entry turns into an uncaught
    exception rather than a wrong branch. ``test_sdk_priority_covers_all_
    registry_providers`` pins the KEY axis only (priority + hosted key set), and
    ``test_the_lane_gate_registry_covers_the_v2_extractor_registry`` compares
    key sets — neither reaches the model id.

    Non-vacuity (measured, not argued): popping any one entry from
    ``_SESSION_LLM_DEFAULT_MODELS`` — e.g. ``venice``, which #8133 added — reds
    this test; the priority tuple still names the provider, so the KeyError it
    prevents is reachable.
    """
    from tortoise.sdk import (
        _SESSION_LLM_DEFAULT_MODELS,
        _SESSION_LLM_PROVIDER_PRIORITY,
    )

    # Every DEFAULT_MODELS entry must be served by a registered provider (a
    # model id for a provider nothing can select is dead config, and hides the
    # real answer when the two tuples are compared only one way round).
    stray = set(_SESSION_LLM_DEFAULT_MODELS) - set(_SESSION_LLM_PROVIDER_PRIORITY)
    assert not stray, (
        f"_SESSION_LLM_DEFAULT_MODELS names provider(s) {sorted(stray)} that are "
        f"not in _SESSION_LLM_PROVIDER_PRIORITY — no capture can ever select "
        f"them, so the model id is dead config (#8133)"
    )
    missing = set(_SESSION_LLM_PROVIDER_PRIORITY) - set(_SESSION_LLM_DEFAULT_MODELS)
    assert not missing, (
        f"provider(s) {sorted(missing)} are in _SESSION_LLM_PROVIDER_PRIORITY "
        f"but have no _SESSION_LLM_DEFAULT_MODELS entry — "
        f"sdk._build_session_llm_extractor raises an uncaught KeyError on the "
        f"first capture of a deployment configured with only that provider "
        f"(#8133; the exact 'gate says configured, builder cannot build' "
        f"divergence this PR exists to close)"
    )


def test_a_venice_only_deployment_extracts(monkeypatch):
    """#8133: venice-only is a SUPPORTED configuration and must EXTRACT.

    Reproduced on main before the fix (venice-only env, every other provider
    key unset):::

        resolve_extractor_provider(): ('venice', ['venice'])   <- v2 says ready
        _session_llm_provider():      None                     <- lane gate
        _build_session_llm_extractor(): None

    The capture then stored its turns and reported ``extraction_mode:
    "no-provider"`` — silently, while the receipt blamed a key the operator HAD
    configured. The three readings must agree, and agree on venice.

    ``resolve_extractor_provider()``'s standalone-venice branch is what the tree
    does today (#1549, on main) — PRECEDENT, not a recorded decision. No
    recorded decision reaches this: #8133 records the product question as OPEN
    ("needs the owner's call on one question … is ``venice`` a supported
    standalone primary, or is it intentionally fallback-only?"), and its
    2026-11-01 relay comment states in terms that venice-primary behaviour is
    "a thing the code does today … precedent, not a decision". The direction is
    nonetheless the one #8133's Objective and Targets direct — make the lane
    gate agree with the v2 resolver — so the fix is to make the lane gate see
    what the v2 extractor can already serve, not to refuse venice-only
    deployments. A fallback-only RULING would reopen that, and would say so on
    #8133.
    """
    from tortoise import hosted_api
    from tortoise.model_adapters import resolve_extractor_provider
    from tortoise.sdk import (
        _build_session_llm_extractor,
        _session_llm_provider,
    )

    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MODEL", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACTOR_PROVIDER", raising=False)
    for k in hosted_api._LLM_PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VENICE_API_KEY", "sk-test-8133")

    # The v2 extractor's own registry: venice is a standalone primary.
    assert resolve_extractor_provider() == ("venice", ["venice"])
    # The lane gates must now agree with it (they reported None/False before).
    assert hosted_api._llm_provider_available() is True
    assert _session_llm_provider() == "venice"
    extractor = _build_session_llm_extractor()
    assert extractor is not None, (
        "venice-only: the lane gate says a provider is configured but no "
        "extractor can be built — the capture would skip extraction silently"
    )
    # ...and a venice-only capture is no longer a 'no-provider' capture.
    assert hosted_api._llm_provider_available() == (
        _build_session_llm_extractor() is not None)


def test_a_venice_key_does_not_take_over_a_multi_key_deployment(monkeypatch):
    """#8133 discriminator: the fix must NOT change which provider SERVES a
    deployment that already had a legacy key.

    A naive fix (prepending venice to ``_SESSION_LLM_PROVIDER_PRIORITY`` to
    "make venice work") would silently re-route every multi-key deployment's
    session extraction onto venice. venice is appended LAST so only a
    venice-ONLY deployment changes behaviour.
    """
    from tortoise import hosted_api
    from tortoise.sdk import _session_llm_provider

    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    for k in hosted_api._LLM_PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VENICE_API_KEY", "sk-test-8133")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-8133")
    assert _session_llm_provider() == "openrouter"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-8133")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert _session_llm_provider() == "deepseek"


def test_the_lane_gate_registry_covers_the_v2_extractor_registry():
    """#8133 Indicator 2: the lane-gate key set must be a SUPERSET of the
    provider key map the v2/ask lanes route over (``_PROVIDER_KEY_ENV``), so a
    provider added there cannot land in one registry only (the #1549 venice
    drift).

    ⚠️ Scope, stated so the guard is not over-claimed: what is pinned HERE is
    the KEY MAP, not ``resolve_extractor_provider``. The resolver used to read
    ``DEEPSEEK_API_KEY``/``OPENROUTER_API_KEY``/``VENICE_API_KEY`` INLINE, so a
    provider added by editing only those inline reads stayed green here — the
    residual this test's docstring named. That residual is CLOSED: the resolver
    now derives its key presence from ``_PROVIDER_KEY_ENV``
    (``_provider_keys_present``), and
    ``test_resolve_extractor_provider_reads_no_inline_provider_keys`` fails if
    an ``*_API_KEY`` name reappears inside it, while
    ``test_the_v2_resolver_honours_exactly_the_provider_key_map`` pins the
    map → behaviour direction. So within ``tortoise.model_adapters`` the map is
    the single registration site for the routing lanes' key axis, in both
    directions — and for BOTH lanes: since review cycle 7 the ask lane's
    ``keyed`` is derived from it too
    (``test_resolve_reader_provider_derives_its_keys_from_the_registry``).

    ⚠️ NOT claimed: that this map is the only place a provider KEY NAME is
    registered anywhere in the repo. ``tortoise.ingest._PROVIDERS`` carries the
    same env-var names for the LANE GATE, and a hosted deployment must register
    there too — the ``missing`` assertion below is what pins agreement, and
    ``test_the_lane_gate_registry_covers_the_v2_extractor_registry`` is the
    guard that fails when it is skipped. "Single site" here is scoped to this
    module's two resolvers, which is what the registry note claims.

    ``test_sdk_priority_covers_all_registry_providers`` guards the other
    direction (ingest -> priority/hosted); this guards the key map -> lane gate.
    """
    from tortoise import hosted_api
    from tortoise.model_adapters import _PROVIDER_KEY_ENV

    lane_keys = set(hosted_api._LLM_PROVIDER_KEYS)
    v2_keys = set(_PROVIDER_KEY_ENV.values())
    missing = v2_keys - lane_keys
    assert not missing, (
        f"v2 extractor provider key(s) {sorted(missing)} are invisible to the "
        f"capture lane gate — a deployment configured with only those would "
        f"silently skip extraction (#8133); register the provider in "
        f"tortoise.ingest._PROVIDERS"
    )


def test_the_v2_resolver_honours_exactly_the_provider_key_map(no_provider_keys):
    """#8133 (class fix): ``_PROVIDER_KEY_ENV`` is the SINGLE place the v2
    resolver's provider key vars are named, and ``resolve_extractor_provider``
    must honour exactly it — no provider more, none less.
    This is the direction the merged lane-gate guard could not see. Before the
    unification the resolver read three ``os.environ.get("…_API_KEY")``
    literals of its own, so adding a provider to ONE of the two lists (the map
    or the literals) produced a resolver and a lane gate that disagreed again —
    the #8133 defect re-created by the next provider, which is what makes this
    a class fix rather than a one-off.

    Measured one provider at a time, both directions:
      * set ONLY a registered provider's key → whatever the resolver returns is
        a REGISTERED provider (nothing the map does not name can leak out), and
      * the set of providers the resolver promotes to a standalone primary is
        exactly ``_AUTO_PATH_PRIMARIES`` — an EXPLICIT pin, not a policy, so a
        newly registered provider cannot silently become a primary (see below).

    ⚠️ Registering a key is NOT the same act as making that provider an
    auto-path primary (the registry's own note says so), so this test does not
    demand ``primary == provider`` for a new entry: a provider registered as
    fallback-capable would fail with an accusation of the #8133 defect, leaving
    "make it a primary" as the only green path — a routing decision made in a
    registry that is not supposed to make one (review cycle 1, P2). Adding an
    entry to ``_AUTO_PATH_PRIMARIES`` is the deliberate, visible way to say a
    provider IS a primary.

    ⚠️ Deliberately NOT asserted: that this set equals ``_PROVIDER_NAMES`` (the
    explicit-selector enum). ``venice`` is in the map and not in that enum on
    purpose — whether it is a pinnable primary or fallback-only is an OPEN
    product question recorded on #8133, and a test demanding equality would
    silently decide it.
    """
    from tortoise.model_adapters import (
        _PROVIDER_KEY_ENV,
        _PROVIDER_NAMES,
        resolve_extractor_provider,
    )

    #: Providers the AUTO path promotes to a standalone primary TODAY.
    #: Adding a provider to ``_PROVIDER_KEY_ENV`` does not change this set; a
    #: provider that should also be a primary is added HERE, on purpose.
    _AUTO_PATH_PRIMARIES = {
        "deepseek-direct", "openrouter", "venice", "fireworks", "together"}

    honoured = set()
    for key_env in _PROVIDER_KEY_ENV.values():
        os.environ[key_env] = "sk-test-8133"
        try:
            primary, avail = resolve_extractor_provider()
        finally:
            del os.environ[key_env]
        registered = set(_PROVIDER_KEY_ENV)
        if primary is not None:
            assert primary in registered, (
                f"with only {key_env} set, resolve_extractor_provider() returns "
                f"{primary!r} as the primary — a provider _PROVIDER_KEY_ENV does "
                f"not register. The resolver answers from a list other than the "
                f"registry, which is the #8133 divergence"
            )
            assert set(avail) <= registered, (
                f"{key_env}-only pool {avail!r} names provider(s) "
                f"{sorted(set(avail) - registered)} outside _PROVIDER_KEY_ENV"
            )
            honoured.add(primary)

    assert honoured == _AUTO_PATH_PRIMARIES, (
        f"resolve_extractor_provider() promotes {sorted(honoured)} to a "
        f"standalone primary, but _AUTO_PATH_PRIMARIES says "
        f"{sorted(_AUTO_PATH_PRIMARIES)}. If you deliberately made a provider "
        f"an auto-path primary, add it to _AUTO_PATH_PRIMARIES; if you did not, "
        f"the resolver is answering from a list other than the registry (#8133)"
    )
    assert set(_PROVIDER_KEY_ENV) >= _AUTO_PATH_PRIMARIES, (
        f"_AUTO_PATH_PRIMARIES names provider(s) "
        f"{sorted(_AUTO_PATH_PRIMARIES - set(_PROVIDER_KEY_ENV))} that "
        f"_PROVIDER_KEY_ENV does not register — the resolver cannot possibly "
        f"honour them"
    )

    # The OTHER direction of "exactly": a provider registered in the map must
    # actually be ROUTED by the resolver, or its key is read and never used —
    # a deployment holding only that key resolves (None, None), the capture lane
    # reports ``no-provider`` and skips extraction silently: the #8133 symptom
    # class on the opposite axis (review cycle 2, P2; measured — a registry-only
    # entry left every guard green).
    #
    # Parsed from the AST, NOT a whole-source substring: a comment or docstring
    # that merely NAMES the provider must not satisfy this (review cycle 3, P2 —
    # a substring test reported green for a registered-but-unrouted provider as
    # soon as its name appeared in a comment). What counts is a provider name
    # used as a `_chain(...)` argument or as the literal in an
    # `explicit == "…"` comparison: the two places the function routes.
    import ast as _ast
    import inspect as _inspect

    fn_ast = _ast.parse(_inspect.getsource(resolve_extractor_provider))
    routed: set[str] = set()
    for node in _ast.walk(fn_ast):
        if isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name) \
                and node.func.id == "_chain":
            for arg in node.args:
                if isinstance(arg, _ast.Constant) and isinstance(arg.value, str):
                    routed.add(arg.value)
        # `explicit == "…"` ONLY — the selector operand is REQUIRED (review
        # cycle 8, P3). A bare "any Compare against a single string constant"
        # collected `if os.environ.get("X") == "anthropic": raise` as routing
        # "anthropic" while the comment above claimed otherwise, which silently
        # weakened `unrouted` (a provider could be "routed" by a diagnostic
        # comparison and never actually reachable). Both operand orders are
        # accepted, so the Yoda form `"deepseek-direct" == explicit` counts.
        if isinstance(node, _ast.Compare) and len(node.comparators) == 1:
            for sel, const in ((node.left, node.comparators[0]),
                               (node.comparators[0], node.left)):
                if isinstance(sel, _ast.Name) and sel.id == "explicit" \
                        and isinstance(const, _ast.Constant) \
                        and isinstance(const.value, str):
                    routed.add(const.value)
    # Non-vacuity of the narrowing itself: a non-selector string comparison is
    # NOT routing. Without this the broad-collection defect could return and
    # still read green on today's tree.
    _probe = _ast.parse('if os.environ.get("X") == "anthropic": raise ValueError')
    assert not any(
        isinstance(n, _ast.Compare) and isinstance(n.comparators[0], _ast.Constant)
        and isinstance(n.comparators[0].value, str)
        and any(isinstance(s, _ast.Name) and s.id == "explicit"
                for s in (n.left, n.comparators[0]))
        for n in _ast.walk(_probe)
    ), ("the routing scan's selector requirement does not reject a "
        "non-selector string comparison — `routed` would over-collect again")
    unrouted = [p for p in _PROVIDER_KEY_ENV if p not in routed]
    assert not unrouted, (
        f"provider(s) {sorted(unrouted)} are registered in _PROVIDER_KEY_ENV "
        f"but never named in resolve_extractor_provider's routing order (its "
        f"`_chain(...)` arguments / `explicit == ...` comparisons) — their key "
        f"would be read and never used, so a deployment configured with only "
        f"that key resolves (None, None) and the capture silently skips "
        f"extraction. Add the provider to the resolver's `_chain(...)` calls, "
        f"or remove it from the registry."
    )

    # The OTHER direction of "exactly" (review cycle 5, P2): a provider the
    # resolver ROUTES through a literal name that the map does not register.
    # Without this, `if os.environ.get("ANTHROPIC_KEY"): return _chain(
    # "anthropic", ...)` is honoured with every guard green — "anthropic" lands
    # in `routed` but not in `_PROVIDER_KEY_ENV`, so `unrouted` (the map → routing
    # half above) cannot see it, and the inline-literal scan only flags names
    # ending in ``_API_KEY``. Measured mutation; that silence is the #8133
    # divergence on the resolver side, which is what the registry's comment
    # claims is pinned.
    stray_routing = routed - set(_PROVIDER_KEY_ENV)
    assert not stray_routing, (
        f"resolve_extractor_provider() routes provider(s) "
        f"{sorted(stray_routing)} that _PROVIDER_KEY_ENV does not register — the "
        f"resolver HONOURS a provider the registry does not name, so the key "
        f"presence the routing lanes derive (`_provider_keys_present`, consumed "
        f"by BOTH resolvers) and the capture lane gate's key set disagree with "
        f"what this function can serve: the #8133 divergence on the resolver "
        f"side. Register the provider (and its key env var) in "
        f"_PROVIDER_KEY_ENV, or remove it from the routing order. (A provider "
        f"routed here but absent from the CAPABILITY map "
        f"`_SPEC_FAMILY_PROVIDERS` is a different, non-key divergence — that map "
        f"carries model FAMILIES, never reads this registry, and is not what "
        f"this assertion is about.)"
    )

    # The explicit-selector enum is a POLICY set, not the registry; it may only
    # ever be a SHRINKAGE of it (a provider registered but not yet pinnable).
    stray = set(_PROVIDER_NAMES) - set(_PROVIDER_KEY_ENV)
    assert not stray, (
        f"_PROVIDER_NAMES names provider(s) {sorted(stray)} that "
        f"_PROVIDER_KEY_ENV cannot resolve — TORTOISE_EXTRACTOR_PROVIDER would "
        f"accept a value the resolver can never serve"
    )


def test_resolve_extractor_provider_reads_no_inline_provider_keys():
    """#8133 (the structural half): the resolver must not name a provider key
    env var in its own source — every provider key goes through
    ``_PROVIDER_KEY_ENV``.

    A behavioural test cannot catch this: a hard-coded inline read that happens
    to agree with the map today passes every assertion, and only diverges when
    the NEXT provider is added to one list and not the other. So this test
    reads the function's AST and fails on the literal itself.

    ⚠️ It collects EVERY string constant ending in ``_API_KEY`` in the
    function, not just the first argument of an ``os.environ.get`` call
    (review cycle 1, P2): a scan limited to call arguments let
    ``os.environ["FOO_API_KEY"]`` (a Subscript) through, and a resolver
    honouring ``foo`` while the map did not name it is the #8133 divergence
    itself — reproduced, then closed by widening the scan.

    ⛔ RESIDUAL, stated rather than claimed closed (review cycle 2, P2): a read
    whose key NAME never appears as a literal inside this function is still
    invisible — ``os.environ.get(_FOO_KEY_ENV)`` with
    ``_FOO_KEY_ENV = "FOO_API_KEY"`` bound at module level, or a subscript of
    another mapping. Measured: an injected resolver branch of that shape leaves
    this guard green. Closing it needs operand resolution (``ast.Name`` /
    ``ast.Subscript`` → the module constant), which this scan does not do; the
    behavioural guard's "every registered provider is routed" half is what
    catches the practical case, and any inline literal — the shape the original
    drift used — is caught here.

    ``TORTOISE_EXTRACTOR_PROVIDER`` is deliberately exempt — it is the
    selector, not a provider key.
    """
    import ast
    import inspect
    import textwrap

    from tortoise import model_adapters

    src = textwrap.dedent(
        inspect.getsource(model_adapters.resolve_extractor_provider)
    )
    tree = ast.parse(src)

    # EVERY string constant in the function, any node type — subscript keys,
    # keyword args, dict literals, concatenations of literals.
    constants = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    api_key_literals = [c for c in constants if c.endswith("_API_KEY")]
    assert not api_key_literals, (
        f"resolve_extractor_provider() names provider key(s) "
        f"{sorted(api_key_literals)} as literals. Derive them from "
        f"_PROVIDER_KEY_ENV instead (via _provider_keys_present()): a provider "
        f"added to that registry would otherwise be invisible here and the two "
        f"lists drift again — the exact #8133 root. Add the provider to "
        f"_PROVIDER_KEY_ENV and let the resolver pick it up."
    )

    # Non-vacuity: the selector is still read, so the scan is walking a real
    # function body rather than an empty AST.
    assert "TORTOISE_EXTRACTOR_PROVIDER" in constants, (
        "the AST scan found no TORTOISE_EXTRACTOR_PROVIDER literal in "
        "resolve_extractor_provider, so this guard is vacuous — the function "
        "reads that selector and the scan must see it"
    )


def test_no_routing_lane_names_a_provider_key_literal():
    """#8133 (review cycle 1, P2 — the finding's own remedy shape): EVERY
    module-level function in ``tortoise.model_adapters`` must derive provider
    key presence from ``_PROVIDER_KEY_ENV`` and never name a ``*_API_KEY`` var
    itself.

    Why the scan is MODULE-WIDE rather than pinned to one symbol: when this
    guard named only ``resolve_extractor_provider``, ``resolve_reader_provider``
    — the ASK lane, in the SAME module — still carried all three inline reads
    plus a hand-written ``keyed`` dict restating them, and the guard stayed
    green. That is the #8133 shape one lane over, under a comment claiming the
    class was closed (measured at review cycle 6: three inline
    ``os.environ.get("…_API_KEY")`` reads at the ask-lane resolver, single-symbol
    guard green). Auto-discovery means the NEXT function to read a provider key
    inline is caught without editing this test.

    Non-vacuity is asserted, not assumed: the walk must have SEEN both routing
    lanes, so an import-time refactor that renames them cannot silently shrink
    the scan to nothing.

    The scan is NOT gated on a textual `os.environ` substring (review cycle 8,
    P3): that gate made the idiomatic alternative spelling
    ``os.getenv("VENICE_API_KEY")`` — and ``os.environ["…"]``, and any future
    accessor — invisible, i.e. a false negative in the exact direction this
    guard exists for. Measured: an injected
    ``def _probe(): return bool(os.getenv("VENICE_API_KEY"))`` left the gated
    version GREEN. Every module-level function in the module is scanned; the
    committed tree has 26 and zero offenders, so the rule costs nothing today.

    ⛔ RESIDUAL, stated rather than claimed closed: a key NAME built at runtime
    (f-string, concatenation across statements, or a module-level constant like
    ``_FOO_KEY_ENV = "FOO_API_KEY"``) is still invisible — this scan reads
    string literals that are present in the function body.
    """
    import ast
    import inspect
    import textwrap

    from tortoise import model_adapters

    scanned: list[str] = []
    offenders: dict[str, list[str]] = {}
    for name, obj in vars(model_adapters).items():
        if not inspect.isfunction(obj):
            continue
        # Only functions DEFINED here — not imported helpers (``os.getenv``
        # aliases, re-exports) whose source belongs to another module.
        if getattr(obj, "__module__", None) != model_adapters.__name__:
            continue
        try:
            src = textwrap.dedent(inspect.getsource(obj))
        except (OSError, TypeError):  # pragma: no cover — dynamic defs
            continue
        scanned.append(name)
        literals = sorted({
            node.value
            for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.endswith("_API_KEY")
        })
        if literals:
            offenders[name] = literals

    assert not offenders, (
        f"module-level function(s) in tortoise.model_adapters name a provider "
        f"key env var as a LITERAL instead of deriving it from "
        f"_PROVIDER_KEY_ENV: { {k: v for k, v in sorted(offenders.items())} }. "
        f"Derive it via _provider_keys_present() instead — a provider added to "
        f"the registry is otherwise invisible here and the two lists drift "
        f"again, which is the exact #8133 root (two hand-maintained lists in "
        f"one module)."
    )

    for lane in ("resolve_extractor_provider", "resolve_reader_provider"):
        assert lane in scanned, (
            f"the module-wide scan did not see {lane}() among the "
            f"os.environ-reading functions ({sorted(scanned)}), so the guard "
            f"does not actually cover that lane — it would read green over "
            f"precisely the inline read it exists to catch"
        )


def test_resolve_reader_provider_derives_its_keys_from_the_registry(
        monkeypatch, no_provider_keys):
    """#8133 (review cycle 7): the ASK lane's key presence comes from
    ``_PROVIDER_KEY_ENV`` — the same registry the capture lane reads — not from
    three inline literals in ``resolve_reader_provider``.

    Behavioural, and NON-VACUOUS by construction: it re-points one provider's
    entry at an env var name that appears NOWHERE in ``model_adapters`` as a
    literal and sets only that. A resolver still reading its own
    ``DEEPSEEK_API_KEY`` literal cannot see it, so the keyed pool comes back
    empty. Measured on the pre-fix code: ``(None, ['openrouter'])`` — the
    lenient no-key default — where the registry-derived resolver returns
    ``('deepseek-direct', ['deepseek-direct'])``. That delta is the whole point:
    before this, adding a provider to the registry left the ask lane unable to
    key it, which is the #8133 divergence surviving on the other lane.

    ⚠️ Deliberately NOT asserted: that ``keyed`` takes the registry WHOLESALE.
    It is scoped to ``_ASK_PROVIDERS``, because that enum is the ask lane's
    POLICY set — a provider registered in the map but not yet routable on this
    lane must not flip the ``not any(keyed.values())`` lenient-default branch.
    """
    import inspect

    from tortoise import model_adapters

    key_var = "TORTOISE_REVIEW_8133_DEEPSEEK_TOKEN"
    assert key_var not in inspect.getsource(model_adapters), (
        f"{key_var} already appears in tortoise/model_adapters.py, so a "
        f"resolver reading it inline would pass this test for the wrong "
        f"reason — pick a name no literal in the module uses"
    )

    monkeypatch.setitem(
        model_adapters._PROVIDER_KEY_ENV, "deepseek-direct", key_var)
    monkeypatch.setenv(key_var, "sk-test-8133")
    monkeypatch.delenv("TORTOISE_ASK_PROVIDER", raising=False)

    primary, pool = model_adapters.resolve_reader_provider(
        "deepseek/deepseek-v4-flash")
    assert primary == "deepseek-direct", (
        f"with only the REGISTRY-renamed key var {key_var} set, "
        f"resolve_reader_provider() returned primary {primary!r} and pool "
        f"{pool!r}. The ask lane is not deriving key presence from "
        f"_PROVIDER_KEY_ENV — it has its own inline list again, which is the "
        f"#8133 divergence (a provider registered in the map is invisible to "
        f"this lane)."
    )
    assert pool == ["deepseek-direct"], (
        f"expected the pool to hold exactly the keyed provider, got {pool!r}"
    )


def test_dropping_a_provider_from_the_registry_is_a_routing_change_not_a_crash(
        monkeypatch, no_provider_keys):
    """#8133 (review cycle 4, P3): the resolver must not read the registry with
    `_keys[...]` indexing at its branch points.

    Before #8133 the resolver's key reads were ``os.environ.get(...)`` calls that
    did not involve ``_PROVIDER_KEY_ENV`` at all, so removing a provider from the
    map changed NOTHING about the resolver. The refactor made the map
    load-bearing, and a direct ``_keys["venice"]`` read turned that same edit
    into a ``KeyError`` raised inside capture — from a change the guard's own
    message recommends ("…or remove it from the registry"). ``.get(p, False)``
    restores the pre-#8133 semantics: the provider simply stops being routable.

    This is fail-LOUD vs fail-OPEN bookkeeping, not a safety fix (M1 — removing
    ``venice`` from the map — still reds
    ``test_a_venice_only_deployment_extracts``). It pins that the failure mode is
    a routing answer, never an uncaught ``KeyError`` nobody expects at build
    time.
    """
    from tortoise import model_adapters

    monkeypatch.delitem(model_adapters._PROVIDER_KEY_ENV, "venice")
    monkeypatch.delenv("TORTOISE_EXTRACTOR_PROVIDER", raising=False)
    monkeypatch.setenv("VENICE_API_KEY", "sk-test-8133")

    # A venice-only deployment whose provider left the registry: no crash, and
    # no provider — the pre-#8133 answer for a provider the resolver does not
    # know about.
    assert model_adapters.resolve_extractor_provider() == (None, None), (
        "a provider dropped from _PROVIDER_KEY_ENV must fall out of the routing "
        "pool (the pre-#8133 behaviour), not raise a KeyError inside capture"
    )
    # …and the deepseek path still resolves, so the `.get` default does not
    # blanket-disarm the resolver.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-8133")
    primary, avail = model_adapters.resolve_extractor_provider()
    assert primary == "deepseek-direct", (
        f"expected deepseek-direct to still resolve with venice unregistered, "
        f"got {primary!r}"
    )
    assert "venice" not in avail, (
        f"an unregistered provider must not appear in the pool, got {avail!r}"
    )


def test_ask_lane_provider_set_is_registered_in_the_key_registry():
    """#8133 (review cycle 8, P3): every provider the ASK lane can route must
    have a key env var in ``_PROVIDER_KEY_ENV``.

    ``resolve_reader_provider`` now DERIVES ``keyed`` from that map, so a name in
    ``_ASK_PROVIDERS`` the map does not carry is unkeyable by construction —
    ``keyed`` would give it ``False`` forever and it could never be routed. This
    pins the invariant that keeps the two ``_PROVIDER_KEY_ENV[...]`` diagnostics
    unreachable in the committed tree, and it fails HERE (naming both sets)
    instead of surfacing as an unexplained refusal at ask time when someone adds
    a provider to one set only. That is the #8133 shape, so it gets a guard.
    """
    from tortoise.model_adapters import _ASK_PROVIDERS, _PROVIDER_KEY_ENV

    missing = sorted(set(_ASK_PROVIDERS) - set(_PROVIDER_KEY_ENV))
    assert not missing, (
        f"ask-lane provider(s) {missing} can be selected by "
        f"TORTOISE_ASK_PROVIDER but _PROVIDER_KEY_ENV carries no key env var "
        f"for them, so resolve_reader_provider() can never key — and therefore "
        f"never route — them: the #8133 divergence, on the ask lane. Register "
        f"the provider (and its key env var) in _PROVIDER_KEY_ENV, or remove it "
        f"from _ASK_PROVIDERS."
    )


def test_dropping_a_provider_from_the_registry_refuses_the_ask_lane_cleanly(
        monkeypatch, no_provider_keys):
    """#8133 (review cycle 8, P3): the ASK lane's mirror of
    ``test_dropping_a_provider_from_the_registry_is_a_routing_change_not_a_crash``.

    Deriving ``keyed`` from the registry put two direct ``_PROVIDER_KEY_ENV[...]``
    lookups on the ask lane's diagnostics — the explicit-selector "but <KEY> is
    not set" message and the auto path's ``missing=`` set. A provider removed
    from the map is absent from BOTH, so each lookup raised a bare ``KeyError``
    out of ``resolve_reader_provider`` instead of the ``ValueError`` the
    docstring and the ask lane's build wrapper are written against (a
    ``KeyError`` still becomes ``AskReaderUnavailable`` → 502, but the message
    the operator needs is gone). Both now use ``.get``; this pins that a
    registry edit is a clean refusal on this lane too.
    """
    from tortoise import model_adapters

    monkeypatch.delitem(model_adapters._PROVIDER_KEY_ENV, "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-8133")
    monkeypatch.delenv("TORTOISE_ASK_PROVIDER", raising=False)

    # AUTO path: a family only openrouter can serve, its provider unregistered.
    # `qwen/…` is OpenRouter-only, so the servable set does not include the
    # deepseek family's lenient no-key default — this takes the `missing=` path.
    with pytest.raises(ValueError) as auto_exc:
        model_adapters.resolve_reader_provider("qwen/qwen3.8-max")
    assert "openrouter" in str(auto_exc.value), (
        f"the auto-path refusal must name the provider it cannot key, got "
        f"{str(auto_exc.value)!r}"
    )

    # EXPLICIT path: the "but <KEY> is not set" diagnostic.
    monkeypatch.setenv("TORTOISE_ASK_PROVIDER", "openrouter")
    with pytest.raises(ValueError) as expl_exc:
        model_adapters.resolve_reader_provider("qwen/qwen3.8-max")
    assert "openrouter" in str(expl_exc.value), (
        f"the explicit-selector refusal must name the provider it cannot key, "
        f"got {str(expl_exc.value)!r}"
    )
    assert "_PROVIDER_KEY_ENV" in str(expl_exc.value), (
        f"the refusal should say the provider has no registered key env var, "
        f"got {str(expl_exc.value)!r}"
    )


def test_env_example_states_the_real_session_extraction_provider_set():
    """#8133 review round 5: ``.env.example`` IS this repo's env contract (the
    same convention ``tests/test_identifier_tokens_8933.py``,
    ``tests/test_bm25_lexical_8488.py`` and
    ``tests/test_env_contract_covers_supabase_config.py`` pin), and it still
    stated the PRE-#8133 world: the session lane's providers as the legacy four,
    and the priority chain without venice.

    The wrong outcome it prevents, point at it happening: an operator deploying
    with only ``VENICE_API_KEY`` read the template, concluded the capture lane
    needed one of the other four, and reported the #8133 symptom ("capture skips
    extraction") on a deployment where the code now works — the same defect one
    step earlier in the operator's life.

    Derived, not literal, on purpose: the next provider registered in
    ``ingest._PROVIDERS`` must RED this test rather than silently leave the
    template stale — a longer hand-list is the drift class #8133 exists to
    close (compare ``providers/{openrouter,deepseek,openai,gemini}`` hardcoded
    in five places before it).

    Non-vacuity (measured against the pre-fix block): both assertions fail —
    ``VENICE_API_KEY`` is absent from the provider list and ``venice`` from the
    priority chain, and no VENICE line in the evals paragraph says "capture".
    """
    from pathlib import Path

    from tortoise import hosted_api
    from tortoise.sdk import _SESSION_LLM_PROVIDER_PRIORITY

    env = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
    start = env.index("POST /v1/sessions extraction")
    block = env[start:env.index("KEY SOURCE — the keys are split by surface", start)]

    # (1) the provider LIST must name every key the lane gate consumes. The
    # template abbreviates all but the last (``A/B/C/D/E_API_KEY``), so the
    # parenthetical is normalised back to env-var names before comparing.
    clause = re.search(r"when a provider key is configured[\s#]*\(([^)]*)\)", block, re.S)
    assert clause, (
        ".env.example no longer names the session-extraction provider keys in a "
        f"parenthetical, so this pin cannot read them:\n{block}"
    )
    listed = {
        t if t.endswith("_API_KEY") else f"{t}_API_KEY"
        for t in re.split(r"[^A-Z0-9_]+", clause.group(1)) if t
    }
    consumed = set(hosted_api._LLM_PROVIDER_KEYS)
    assert listed == consumed, (
        f".env.example's session-extraction block names {sorted(listed)} but the "
        f"capture lane gate consumes {sorted(consumed)} — an operator following "
        f"the template configures a key the lane ignores (or misses one it "
        f"accepts), which is the #8133 report one step earlier"
    )

    # (2) ...and the PRIORITY chain must be the tuple the code actually walks.
    chain = " > ".join(_SESSION_LLM_PROVIDER_PRIORITY)
    assert chain in block, (
        f".env.example does not state the real first-configured-wins chain "
        f"({chain!r}) — that order is a deploy-time decision (#329), so a stale "
        f"chain sends the capture to a provider the operator did not expect:\n"
        f"{block}"
    )

    # (3) the evals-home paragraph must say venice is a CAPTURE key, not an
    # ask/longmem-only one — a reader otherwise routes the capture around it.
    evals = env[env.index("The evals home holds"):]
    evals = evals[:evals.index("OPENROUTER_API_KEY=")]
    venice_lines = [ln for ln in evals.splitlines() if "VENICE" in ln]
    assert venice_lines, (
        "the evals-home paragraph no longer names VENICE at all — its role in "
        "the capture lane (#8133) went with it"
    )
    assert any("capture" in ln.lower() for ln in venice_lines), (
        "the evals-home paragraph still describes VENICE as an ask/longmem-only "
        f"key (#8133 registered it in ingest._PROVIDERS, which the session "
        f"CAPTURE lane reads): {venice_lines}"
    )


# ── The runbook's venice row must state the lane each rule holds for ──────

def test_the_runbook_venice_row_states_the_lane_each_rule_holds_for(monkeypatch):
    """#8133 review round 7: ``docs/infra-runbook.md`` §4.6 is the table the
    operator reads BEFORE setting the key on the hosted deployment, and the two
    capture lanes disagree about what a venice key does.

    - the SESSION lane walks ``sdk._SESSION_LLM_PROVIDER_PRIORITY``, where
      venice is appended LAST and is therefore inert whenever a legacy key is
      present (``test_a_venice_key_does_not_take_over_a_multi_key_deployment``);
    - the HOSTED v2 lane does not read that tuple at all — it resolves through
      ``resolve_extractor_provider`` → ``build_extractor_model``, which rotates
      over the whole configured pool per the #1549 pilot.

    The row this replaces said "a venice key present alongside a legacy key
    NEVER takes the capture over" as a flat statement about the product. On the
    hosted deployment — the default lane, and the one this PR newly gives the
    key to (``deploy-hosted.yml`` stages ``VENICE_API_KEY`` into the payload) —
    that is false: with three keys set the
    pool is ``RotatingModel``, venice-first at weight 0.50. An operator sets the
    key expecting a fallback and gets ~half of session extraction served by
    venice at a different cost/quality mix.

    Derived, not literal: the share is read off the pool the code actually
    builds, so re-weighting #1549 reds this test instead of leaving the row
    narrating an old pilot. Non-vacuity (measured against the pre-fix row):
    neither ``hosted`` nor ``0.50`` appears, so both assertions fail there.
    """
    from pathlib import Path

    from tests._provider_env import pin_provider_routing_env
    from tortoise.model_adapters import build_extractor_model

    pin_provider_routing_env(monkeypatch)  # a hermetic pool, not this box
    for name in ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "VENICE_API_KEY"):
        monkeypatch.setenv(name, "sk-test-8133")

    pool = build_extractor_model()
    assert type(pool).__name__ == "RotatingModel", (
        "three configured providers no longer build the #1549 rotation — this "
        "pin assumes the rotating pool"
    )
    providers = [getattr(p, "provider", "") for p in pool.providers]
    assert providers[0] == "venice", (
        f"the rotation is no longer venice-first: {providers} — the runbook "
        f"row's share belongs to whichever lane leads the pool"
    )
    share = pool.weights[0]

    runbook = (Path(__file__).resolve().parent.parent / "docs/infra-runbook.md").read_text()
    row = next(
        (ln for ln in runbook.splitlines() if ln.startswith("| `VENICE_API_KEY`")),
        None,
    )
    assert row, (
        "docs/infra-runbook.md §4.6 no longer carries a `VENICE_API_KEY` row — "
        "the key this PR newly delivers to the hosted deployment is undocumented"
    )
    assert "session" in row.lower(), (
        "the venice row no longer names the SESSION lane, so its 'never takes "
        f"the capture over' claim reads as a product-wide one (#8133 r7): {row}"
    )
    assert "hosted" in row.lower(), (
        "the venice row does not name the HOSTED v2 lane, which rotates over "
        f"the pool and does take the capture over: {row}"
    )
    assert f"{share:.2f}" in row, (
        f"the venice row does not state the #1549 share the pool actually "
        f"gives it ({share:.2f}), so the operator cannot price the key: {row}"
    )


# ── The "keyless capture" helpers must scrub the DERIVED provider set ──────
#
# #8133 registered ``venice`` in ``ingest._PROVIDERS``, which is the registry
# these helpers' four-key hand-lists had never heard of. Three modules whose
# whole premise is "no LLM extraction runs (no network, no mock)" therefore
# started building a REAL ``OpenAICompatModel`` against
# ``https://api.venice.ai/api/v1`` on any box with an ambient ``VENICE_API_KEY``
# — and issuing a billed request — while staying green in CI, which has none.
# That is the #3695 / #5477 class verbatim (``tests/conftest.py``: "green in CI
# and red on a venice-configured box").
#
# The guard below is the durable half: the helpers must scrub the set the
# REGISTRIES define, so a fifth provider cannot re-open the hole, and the
# scrub must be observable from outside the helper (the ambient key really is
# gone), not just asserted inside its own docstring.

#: ``(module, helper)`` for every module that declares a keyless capture as a
#: callable helper. The helper name differs per module, so it is named rather
#: than guessed. ``tests/test_capture_backlog_4197.py`` scrubs inside its
#: ``places`` fixture (it needs ``tmp_path``) and is covered by its own
#: behaviour test instead —
#: ``test_backlog_process_notes_a_missing_key_only_for_a_self_hosted_target``,
#: which is red on a venice-configured box with the hand-list and green with the
#: derived set.
#:
#: ``tests/test_8501_capture_path_anchor.py`` was the module this sweep first
#: missed (review round 4): it declared no helper at all — the four-key hand-list
#: was INLINED in two test bodies, so a guard keyed on ``(module, helper)`` could
#: not see it. Its ``_keyless`` helper plus the entry that followed WERE the repair,
#: and that coverage is now GONE rather than merely stale: #4282 deleted the module
#: together with ``TortoiseSDK.capture_session`` (see the note on
#: ``_KEYLESS_CAPTURE_HELPERS`` below). Recorded in past tense on purpose — the
#: durability claim above held for that module and no longer can.
#:
#: ``tests/test_doctor.py`` was the next module in that population (review rounds
#: 6-7): its hand-list lived in the ``clean_llm_env`` FIXTURE, not in a capture
#: helper, so neither the sweep nor this guard could reach it. It is not a capture
#: path — the premise is doctor's keyless ⚠️/❌ line — but the mechanism is the
#: same one, and after #8133 an ambient ``VENICE_API_KEY`` flipped doctor's line to
#: ``✅ … (venice, model deepseek-v4-flash)`` while CI (no such key) stayed green.
#: Its ``_keyless_llm_env`` helper is what the fixture now calls.
#: ``tests/test_8501_capture_path_anchor.py`` was the module this sweep first
#: reached, and ``tests/test_session_semantic_retrieval.py`` alongside it — both
#: #4282-deleted together with ``TortoiseSDK.capture_session``, the door their
#: ``_keyless`` helper was reached through. The entries go WITH the modules: a
#: helper list that still named them would make this sweep import a module the
#: tree does not carry, so the guard would red on its own stale list rather than
#: on an ambient key.
_KEYLESS_CAPTURE_HELPERS = (
    ("tests.test_turn_embedding_write_path_4194", "_keyless"),
    ("tests.test_capture_secret_redaction_4911", "_keyless"),
    ("tests.test_capture_redaction_sinks_5445", "_keyless"),
    ("tests.test_4199_dense_scope_coverage", "_offline_llm"),
    ("tests.test_doctor", "_keyless_llm_env"),
)


def _derived_provider_key_envs() -> tuple[str, ...]:
    """Every provider API-key env var — the SHARED derivation.

    ``tests/_provider_env.py::provider_key_envs`` is the one copy of
    ``_llm_provider_keys() | _PROVIDER_KEY_ENV.values()``; ``conftest`` calls the
    same function. It is NOT ``from tests.conftest import provider_key_envs`` —
    that re-executes conftest's top-level code mid-session and re-points the
    journal (``tests/_embedded.py`` review P0) — which is why the derivation
    lives in the stdlib-only helper module rather than in conftest.

    Keys-only on purpose: the whole routing set also carries the four SELECTOR
    envs, and clearing ``TORTOISE_SESSION_LLM_MOCK`` would make this guard pass
    for the wrong reason (the mock seam, not the key scrub).
    """
    return provider_key_envs()


@pytest.mark.parametrize("module_name,helper_name", _KEYLESS_CAPTURE_HELPERS)
def test_a_keyless_capture_helper_scrubs_every_registered_provider_key(
        monkeypatch, module_name, helper_name):
    """An ambient key for ANY registered provider must not survive the helper.

    Every key is set ambient (as a developer box or a cell would have it), then
    the module's own keyless helper is called and the extractor must still be
    unbuildable. On the pre-#8133 helpers this fails on ``VENICE_API_KEY``: the
    hand-list omits it, so ``_build_session_llm_extractor()`` returns a live
    billed extractor instead of ``None``.
    """
    import importlib

    module = importlib.import_module(module_name)
    helper = getattr(module, helper_name)

    keys = _derived_provider_key_envs()
    assert "VENICE_API_KEY" in keys, (
        "the derived provider-key set lost VENICE_API_KEY — the #8133 "
        "registration regressed, so this guard would be vacuous"
    )
    for name in keys:
        monkeypatch.setenv(name, "ambient-from-the-box")

    helper(monkeypatch)

    from tortoise.sdk import _build_session_llm_extractor

    assert _build_session_llm_extractor() is None, (
        f"{module_name}.{helper_name} leaves an extraction path open on an "
        f"ambient provider key — the module's premise is 'no network, no "
        f"mock', so this is a billed egress event in a test that promises "
        f"none (#8133 review; #3695 / #5477 class)"
    )


def test_analyze_keys_subset_of_session_keys():
    """#1197: every analyze._LLM_PROVIDERS key must be usable by the SESSION
    extractor — an analyze-only key (in analyze but not in ingest._PROVIDERS)
    would open the hosted provider check while sdk._build_session_llm_extractor
    builds None → mid-capture failure. A naive subset-vs-union check is
    tautological (_llm_provider_keys() unions analyze in by construction);
    the real invariant is: every analyze key must be an INGEST provider key."""
    from tortoise.ingest import _PROVIDERS  # noqa: I001
    from tortoise.analyze import _LLM_PROVIDERS

    ingest_keys = {key_env for _url, key_env in _PROVIDERS.values() if key_env}
    extra = set(_LLM_PROVIDERS) - ingest_keys
    assert not extra, (
        f"analyze-only key(s) {sorted(extra)} are not ingest provider keys — "
        f"they would open the hosted provider check while "
        f"sdk._build_session_llm_extractor cannot consume them; add them to "
        f"ingest._PROVIDERS or exclude them from the session key union"
    )


# ── capture_session honors the fail-closed / LLM-default contract ──────────


@pytest.fixture()
def client(monkeypatch):
    """TestClient with auth override + temp FalkorDBLite DB.

    Auth is overridden so the handler body actually runs — the extraction
    gate sits AFTER auth, so without a valid team the request would 401 before
    ever reaching the provider check (previously the test was vacuous: the
    `in (401, 503)` assertion could only ever observe the auth 401). The SDK patch lets the 200
    path (quota check, graph writes) run against an embedded temp DB.
    TORTOISE_SESSION_LLM_MOCK=1 installs the offline MockModel extractor so
    the LLM path runs with zero network.
    """
    from tests._verdict import verdict_client  # noqa: I001
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_org] = lambda: {
            # C5 #2114 (#2260): legacy tt_ class — scope-less key_id dicts 403
            # the data-plane gates otherwise (mirrors #2241 migration).
            "org_id": "test-team-722", "key_id": "test-key-722",
            "legacy_full_access": True, "tier": "free",
            # #4010: the sessions gate is fail-closed on a MISSING key now
            # (the lenient 1000 fallback is deleted) — the override must
            # carry the resolved value: unlimited → explicit None.
            "max_sessions": None,
            # #10133: the capture gate's fail-closed presence check now binds
            # on `max_points` (the limit that actually binds on capture), so a
            # resolved limits dict must carry it.
            "max_points": 10000,
        }
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch/_restore_tortoise_sdk_init copies).
        with patched_tortoise_sdk(db_path):
            # #1927: session_recording defaults ON (no consent gate) — the
            # explicit opt-in below keeps the capture-gate tests (422/200)
            # deterministic regardless of default drift. Provision the Team
            # node first (the state writer is MATCH...SET).
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "CREATE (t:Team {id:$id, onboarding_state:$st})",
                params={"id": "test-team-722", "st": "{}"},
            )
            ha_mod._update_onboarding_state(
                "test-team-722", session_recording=True)
            with verdict_client(app) as tc:
                yield tc


def test_no_provider_stores_and_surfaces_not_extracted(
        monkeypatch, client, no_provider_keys):
    """#3892 (owner ruling 2026-09-18): with NO provider key the hosted
    capture still STORES the session and its turns, skips ONLY the LLM
    extraction into memory points, and reports the visible "stored, not yet
    extracted" state — never a refusal, never a silent zero.

    This test is the mutation guard for that ruling: reinstating the old
    503-first refusal (or dropping the store) makes it RED.
    """
    marker = "keylessstoreproofzzq"
    conv = [{"role": "user",
             "content": f"we decided the {marker} capture must store its turns"}]
    r = client.post("/v1/sessions", json={"conversation": conv})
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    sid = body["session_id"]

    # (1) visible, truthful receipt — what was saved, what is missing, how to
    # enable the rest. Never silent, never an opaque failure.
    assert body["extraction_mode"] == "no-provider", body
    assert body["extracted"] == 0, body
    assert body["turns"] == 1, body
    assert body["errors"] == [], body
    warnings = " ".join(body["warnings"])
    assert "no LLM provider key" in warnings
    assert "STORED" in warnings and "searchable" in warnings

    # (2) it LANDED — the Session + its turn Point exist and are wired.
    import tortoise.hosted_api as ha_mod
    sdk = ha_mod._make_sdk(namespace="test-team-722")
    proj = sdk._get_proj()
    wired = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point) RETURN count(t)",
        params={"sid": sid}).result_set
    assert wired[0][0] == 1, "the keyless capture must store its turn Point"

    # (3) distinguishable from a fully-processed capture — never a false
    # "fully saved to memory".
    st = proj.g.query(
        "MATCH (s:Session {id:$sid}) "
        "RETURN s.capture_ok, s.capture_extractor",
        params={"sid": sid}).result_set[0]
    assert st[0] is False and st[1] == "none", st

    # (4) retrievable through the EXISTING read path, with no key present.
    s = client.get("/v1/search", params={"q": marker})
    assert s.status_code == 200, s.text[:300]
    assert any(marker in (h.get("content") or "")
               for h in s.json()["results"]), s.json()


def test_keyless_session_is_extraction_upgradable_with_a_key(
        monkeypatch, client, no_provider_keys):
    """#3892 / #4007: the keyless session records lane "none" + capture_ok
    False, and the hosted retry gate accepts "none" — so a LATER capture of
    the SAME session_id WITH a key RE-EXTRACTS on explicit request, instead of
    silently replaying. Never automatic: only the re-capture triggers it."""
    conv = [{"role": "user", "content": "we decided to ship the upgrade path"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-keyless-upgrade"})
    assert r1.status_code == 200, r1.text[:400]
    assert r1.json()["extraction_mode"] == "no-provider", r1.json()

    # A key appears (explicit configuration) — the SAME session is re-captured
    # on request. Extraction must RUN (the #2335 TRUE retry), not replay.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-keyless-upgrade"})
    assert r2.status_code == 200, r2.text[:400]
    assert r2.json()["extraction_mode"] not in ("no-provider", "replayed"), \
        r2.json()


def test_hosted_m2_lane_discloses_the_refused_keyless_retry(
        monkeypatch, client, no_provider_keys):
    """#4188 / #4007 parity with the SDK's
    `test_m2_lane_refuses_the_keyless_retry_and_says_so`: a keyless session
    re-captured WITH a key while the deployment is on the non-convergent M2
    lane REPLAYS (the retry stays refused), and the receipt says WHY — never
    the false "already captured" of a fully-extracted session."""
    conv = [{"role": "user", "content": "we decided to ship the upgrade path"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-hosted-m2-keyless"})
    assert r1.json()["extraction_mode"] == "no-provider", r1.json()

    # A key appears, but this deployment selects the M2 lane: the re-attempt
    # is refused (M2 is non-convergent) — and DISCLOSED.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-hosted-m2-keyless"})
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["extraction_mode"] == "replayed", body
    warnings = " ".join(body["warnings"])
    assert "stored WITHOUT a provider key" in warnings, warnings
    assert "no extraction has ever run" in warnings, warnings
    assert "TORTOISE_SESSION_EXTRACTOR=m2" in warnings, warnings


def test_metering_counts_a_grown_keyless_recapture(
        monkeypatch, no_provider_keys, client):
    """#4188 (review cycle 3): the turn loop runs for EVERY request, so a
    keyless re-capture of a GROWN transcript writes NEW turn Points even
    though its branch extracts nothing. It must be metered — keying the meter
    on which branch ran (not on the actual write) was a billing/abuse blind
    spot.

    This test TOGGLES the mock seam mid-body, so fixture ORDER is load-bearing:
    ``no_provider_keys`` runs BEFORE ``client`` (pytest instantiates same-scope
    fixtures in signature order), which lets ``client`` re-arm
    TORTOISE_SESSION_LLM_MOCK=1 for leg 1; leg 2 then deletes it in the body to
    go keyless. Scrub-after-client would silently weaken leg 1 into a second
    keyless capture (#3695)."""
    import tortoise.hosted_api as ha_mod
    meter: list = []
    monkeypatch.setattr(
        ha_mod, "_record_write_op",
        lambda org, nodes_written=0: meter.append(
            (org["org_id"], nodes_written)))

    # 1) keyed capture (mock seam on) succeeds → a fresh write is metered.
    one = [{"role": "user", "content": "first turn"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": one, "session_id": "s-meter-grown"})
    assert r1.status_code == 200, r1.text
    # ORDERING GUARD (#3695): leg 1 must really be the KEYED capture. If the
    # scrub landed after the ``client`` fixture the seam would be gone and
    # this leg would silently become a second keyless capture — a green test
    # covering nothing.
    assert r1.json()["extraction_mode"] != "no-provider", r1.json()
    assert meter, "a fresh capture must be metered"

    # 2) keyless re-capture of the SAME session with a GROWN transcript: the
    #    prior SUCCEEDED (so the retry gate does NOT fire) but the turn loop
    #    writes a new turn Point — metered on the actual write.
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    meter.clear()
    grown = [*one, {"role": "assistant", "content": "second turn"}]
    r2 = client.post("/v1/sessions", json={
        "conversation": grown, "session_id": "s-meter-grown"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["extraction_mode"] == "no-provider", r2.json()
    assert meter, \
        "a grown keyless re-capture writes a new turn Point and must be metered"


def test_keyless_recapture_of_unchanged_transcript_meters_nothing(
        monkeypatch, client, no_provider_keys):
    """#4188 (review cycle 1, P2): a KEYLESS re-capture of an UNCHANGED
    transcript is an idempotent no-op — its turn ids are deterministic, so the
    loop MERGEs onto the same Points and writes ZERO nodes. `retry_failed_
    capture` is nevertheless True for it (the prior lane is "none"), so a
    meter keyed on which branch ran fires a phantom write-op on every re-POST
    (and charges the full transcript length on the abuse leg) — the #1827
    class, reopened for the keyless shape. The meter must stay SILENT."""
    import tortoise.hosted_api as ha_mod
    meter: list = []
    monkeypatch.setattr(
        ha_mod, "_record_write_op",
        lambda org, nodes_written=0: meter.append(
            (org["org_id"], nodes_written)))

    conv = [{"role": "user", "content": "an unchanged keyless transcript"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-meter-noop"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["extraction_mode"] == "no-provider", r1.json()

    # Re-POST the IDENTICAL transcript while still keyless: the retry gate is
    # armed (prior lane "none") but the turn loop writes nothing.
    meter.clear()
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-meter-noop"})
    assert r2.status_code == 200, r2.text
    assert not meter, (
        "an unchanged keyless re-capture writes ZERO nodes — the meter must "
        f"not fire (phantom write-op): {meter}"
    )


def test_prior_turn_count_read_failure_does_not_500_a_recapture(
        monkeypatch, client, no_provider_keys):
    """#4188 (review cycle 3): the prior-stored-turn read feeds ONLY the
    write-op meter, and it runs AFTER the Session MERGE has committed. A
    transient graph error there must not 500 the capture, and must not abort
    the keyless→keyed upgrade; it falls back to 0, which makes the meter
    OVER-count (the documented conservative posture) rather than skip."""
    import tortoise.hosted_api as ha_mod
    from tortoise.projection import _GuardedGraph

    meter: list = []
    monkeypatch.setattr(
        ha_mod, "_record_write_op",
        lambda org, nodes_written=0: meter.append(
            (org["org_id"], nodes_written)))

    conv = [{"role": "user", "content": "prior-read failure probe"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-priorread"})
    assert r1.status_code == 200, r1.text

    real_query = _GuardedGraph.query
    # ⛔ THE NEEDLE MUST NAME THE ONE READ THIS LEG INJECTS INTO (#10000). It
    # names the prior-count read, which #10000 rewrote to read the session's own
    # turn account beside the node count (an armed deployment writes no turn
    # node, so a bare walk reads 0 for every session and a replay is billed as a
    # write). #10021 review P2 split that query's two arms — `turn_max_index` is
    # an INDEX and `turn_count` a COUNT, so the `coalesce(...)` that made one
    # value of them could not be converted correctly — and this leg is where
    # that re-point shows up.
    #
    # ⛔ TWO READS PROJECT THE MARK, SO THE MARK ALONE NAMES NEITHER. A bare
    # `s.turn_max_index` also matches `sdk._write_session_and_turns`' prior-mark
    # read (the #1920 stale-turn bound), which spans an implicit string-literal
    # concatenation — so a line-grep misses it, and this leg passed `assert
    # fired` on the WRONG read while injecting a graph failure into the
    # stale-turn sweep as well. What is unique to the prior-count read is the
    # pair: the node walk it counts beside the mark it reads. Re-point the needle
    # when that read's query changes; never delete the leg, and never widen it
    # back to the mark alone — `assert len(fired) == 1` below is what says so.
    needle = "WHERE t.is_episodic = true RETURN s.turn_max_index"
    fired: list[str] = []

    def flaky(self, cypher, *a, **kw):
        if needle in cypher:
            fired.append(cypher)
            raise RuntimeError("transient graph error (test)")
        return real_query(self, cypher, *a, **kw)

    monkeypatch.setattr(_GuardedGraph, "query", flaky)
    meter.clear()
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-priorread"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["extraction_mode"] == "no-provider", r2.json()
    assert fired, (
        "the injected failure never fired — the prior-count read's cypher moved "
        f"and `{needle}` no longer names it; re-point this needle, do not delete "
        "the leg (without it this leg pins nothing)")
    assert len(fired) == 1, (
        f"the needle matched {len(fired)} reads — it must name ONLY the "
        "prior-count read; a match on `sdk._write_session_and_turns`' prior-mark "
        "read injects a graph failure into the stale-turn sweep as well, so this "
        "leg would go on passing after ITS read moved")
    assert meter, (
        "the failed prior-count read must fall back to 0 and let the meter "
        "OVER-count — never 500 and never silently skip"
    )


def test_default_llm_with_provider_key_422_on_empty(monkeypatch, client):
    """P1 #1529: an EMPTY conversation is now rejected with 422 before any
    write (the old "graceful" 200 + extracted:0 is the E2E-8 owned negative
    — an empty conversation is never ok=True). The mock-seam + NON-empty
    conversation still yields 200 with a truthful extraction_mode (the seam
    makes the full 200 path run; the effective-mode field pins the
    honest-reporting behavior: extraction_mode says "llm:mock" because the
    mock route is what actually ran (#822/#1530)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-722")
    r = client.post("/v1/sessions", json={"conversation": []})
    assert r.status_code == 422, r.status_code
    assert "extractable content" in r.json()["detail"]
    # non-empty + mock seam → 200 + truthful mode (the empty gate must not
    # reject a real conversation)
    r2 = client.post("/v1/sessions", json={
        "conversation": [{"role": "user", "content": "we decided to ship it"}]})
    assert r2.status_code == 200, r2.status_code
    body = r2.json()
    assert body["extraction_mode"] == "llm:mock"
    assert body["extraction_provider"] == "mock"
    # E3 (#1535) emits a source-turn resolution warning on the offline mock
    # path — warnings is an additive list; errors must be empty on success.
    assert body["errors"] == []
    assert isinstance(body["warnings"], list)


@pytest.mark.embedded_only  # Epic #1647 (PR #1684): TORTOISE_SESSION_LLM_MOCK is an embedded-lane seam — on docker the v2 extractor's S3 stage runs (mode='real') and the mock cannot search, yielding 0 points; file-order flaky (bidirectional pollution). Docker-lane mock extraction = separate divergence.
def test_default_llm_extracts_points(monkeypatch, client):
    """LLM default actually extracts: the M2 MockModel turns each sentence of
    a dense conversation into a Point (decision/claim regexes are gone)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-722")
    r = client.post("/v1/sessions", json={
        "conversation": [
            {"role": "user",
             "content": "I think the auth dead-end is the top issue. "
                        "We decided to ship serve --http first."},
            {"role": "assistant",
             "content": "Agreed. Evidence suggests the website config is "
                        "the root cause."},
        ],
    })
    assert r.status_code == 200, r.status_code
    body = r.json()
    assert body["extraction_mode"] == "llm:mock"
    assert body["extracted"] >= 1, body  # v2 mock emits one point
    assert all(p["kind"] == "statement" for p in body["points"])
    # Extracted Points are wired to the session (CONTAINS) — same contract as
    # the removed regex loop.
    import tortoise.hosted_api as ha_mod
    sdk = ha_mod._make_sdk(namespace="test-team-722")
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE p.is_episodic IS NULL OR p.is_episodic = false RETURN count(p)",
        params={"sid": body["session_id"]},
    ).result_set
    assert rows[0][0] == body["extracted"], \
        "every extracted LLM Point must be CONTAINS-connected to the session"


# ── #1530 P2: gate match + route recording on the hosted path ───────────────

def test_openai_only_key_v2_503_not_500(
        monkeypatch, client, no_provider_keys, caplog):
    """#1530 gate match on the hosted path: an openai-only deployment passes
    the broad outer gate (_llm_provider_available) but the v2 extractor's
    adapter cannot consume OPENAI_API_KEY — the inner gate's ValueError
    converts to a clean fail-closed 503, NEVER an uncaught 500 (the #1468
    divergence lesson). P1 #1529: the request must be NON-empty — the
    whole-conversation blank gate (422) precedes the inner v2 gate, so an
    empty body would 422 instead of exercising the provider-mismatch path.

    ``no_provider_keys`` is load-bearing (#3695): the inner gate is decided by
    ``resolve_extractor_provider``, which also honours VENICE_API_KEY, so
    without the scrub an ambient venice key turns this 503 into a 200.

    #16026: the 503's ``detail`` no longer repeats the adapter's provider-gate
    text — that names DEEPSEEK_API_KEY / OPENROUTER_API_KEY, i.e. which keys the
    SERVER holds, which a hosted tenant can neither see nor act on. It carries a
    quotable ``err_<12hex>`` instead, and the switch names go to the server log
    beside that same ref (``caplog`` proves both halves)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    r = client.post("/v1/sessions", json={"conversation": [
        {"role": "user", "content": "we decided to ship it"}]})
    assert r.status_code == 503, r.status_code
    detail = r.json()["detail"]
    # The customer's half: a sentence + a ref, and NO provider key names.
    assert "DEEPSEEK_API_KEY" not in detail, detail
    assert "OPENROUTER_API_KEY" not in detail, detail
    ref = re.search(r"err_[0-9a-zA-Z]+", detail)
    assert ref, f"the 503 must carry a quotable ref: {detail!r}"
    assert "temporarily unavailable" in detail, detail
    # The operator's half: the SAME ref beside the provider-gate text, server-side.
    fault_logs = [rec.getMessage() for rec in caplog.records
                  if ref.group(0) in rec.getMessage()]
    assert fault_logs, (
        "the raw provider-gate text must be logged beside the ref so a report "
        f"quoting it can be matched to the failure: {[r.getMessage() for r in caplog.records]!r}")
    assert any("DEEPSEEK_API_KEY" in msg for msg in fault_logs), fault_logs


@pytest.mark.embedded_only  # Epic #1647 (PR #1684): mock-seam extraction (S3-stage lane divergence) — see test_default_llm_extracts_points
def test_hosted_capture_records_deepseek_direct_route(monkeypatch, client):
    """The hosted capture response records the resolved v2 route + provider
    (parity with the SDK path by construction, #1530 D8)."""
    import requests as _requests

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content":
                "{\"entities\": [{\"name\": \"the strategy\", "
                "\"kind\": \"core:strategy\", \"lifecycle\": \"created\", "
                "\"supersedes\": null, \"note\": null}], "
                "\"events\": [{\"content\": \"we decided on the new strategy\", "
                "\"eventKind\": \"core:decision\", "
                "\"about_entities\": [\"the strategy\"]}], "
                "\"points\": [{\"content\": \"the new strategy is durable\", "
                "\"pointKind\": \"statement\", "
                "\"about_entities\": [\"the strategy\"]}], "
                "\"operators\": [], \"chain_notes\": [], "
                "\"link_before_create\": []}"}}],
                "usage": {}}

    def _fake_post(self_or_url, url=None, **kwargs):
        return _FakeResp()

    # Epic #1647 (PR #1684): adapters call self._session.post — patch the
    # Session seam (the requests.post patch never intercepted → real network)
    monkeypatch.setattr(_requests.Session, "post", _fake_post)
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_EXTRACT_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    r = client.post("/v1/sessions", json={"conversation": [
        {"role": "user", "content": "we decided on the new strategy"},
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_mode"] == "llm:deepseek-direct"
    assert body["extraction_provider"] == "deepseek-direct"
    assert body["extracted"] >= 1


# ── P1 (#1529): the CLI consumer (status-only) must not report success on a
#    failed capture — the hosted API surfaces extraction failures as 200 +
#    additive body errors (extraction_mode "error"/"empty"), so the body is
#    the only failure signal a status-only consumer sees.


def test_cmd_session_capture_mode_error_exits_1(tmp_path, monkeypatch):
    """P1: a 200 body with extraction_mode 'error' + errors → exit 1 + stderr —
    never 'Captured session: …' with extracted: 0."""
    import json

    from tortoise.__main__ import _cmd_session_capture, _parse_transcript

    # #3615: capture requires explicit consent — the credential alone is not it.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    # #3963: the CLI now spools before it uploads — isolate the spool so this
    # test never writes into the developer machine's real capture spool.
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    f = tmp_path / "transcript.txt"
    f.write_text("User: we decided to ship it\nAssistant: agreed\n")
    assert _parse_transcript(f.read_text()), "transcript must parse to turns"

    payload = {"session_id": "s-err", "extraction_mode": "error",
               "errors": ["RuntimeError: provider returned 500"],
               "extracted": 0, "warnings": []}

    class _FakeResp:
        def read(self):
            return json.dumps(payload).encode()

    class _FakeCtx:
        def __enter__(self):
            return _FakeResp()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _FakeCtx())
    args = type("A", (), {"file": str(f)})()
    assert _cmd_session_capture(args, "api-key", "http://api") == 1


def test_cmd_session_capture_mode_empty_exits_1(tmp_path, monkeypatch):
    """P1: a 200 body with extraction_mode 'empty' → exit 1 (an empty
    conversation is a failure on the hosted surface, 422 in-band)."""
    import json

    from tortoise.__main__ import _cmd_session_capture, _parse_transcript

    # #3615: without the opt-in the function returns 1 for a DIFFERENT reason —
    # this test must exercise the extraction-mode branch, so ask for capture.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    # #3963: spool isolation (see the mode-error test above).
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    f = tmp_path / "transcript.txt"
    f.write_text("User: we decided to ship it\nAssistant: agreed\n")
    assert _parse_transcript(f.read_text())

    payload = {"session_id": "s-empty", "extraction_mode": "empty",
               "errors": ["no extractable content — empty or blank conversation"],
               "extracted": 0, "warnings": []}

    class _FakeResp:
        def read(self):
            return json.dumps(payload).encode()

    class _FakeCtx:
        def __enter__(self):
            return _FakeResp()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _FakeCtx())
    args = type("A", (), {"file": str(f)})()
    assert _cmd_session_capture(args, "api-key", "http://api") == 1


def test_cmd_session_capture_success_still_returns_0(tmp_path, monkeypatch, capsys):
    """P1 regression: the happy path stays green — a successful capture body
    (truthful mode, no errors) still prints 'Captured session:' and returns 0."""
    import json

    from tortoise.__main__ import _cmd_session_capture, _parse_transcript

    # #3615: capture requires explicit consent — the credential alone is not it.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    # #3963: spool isolation (see the mode-error test above).
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    f = tmp_path / "transcript.txt"
    f.write_text("User: we decided to ship it\nAssistant: agreed\n")
    assert _parse_transcript(f.read_text())

    payload = {"session_id": "s-ok", "extraction_mode": "llm:mock",
               "extraction_provider": "mock", "extracted": 1,
               "points": [], "errors": [], "warnings": []}

    class _FakeResp:
        def read(self):
            return json.dumps(payload).encode()

    class _FakeCtx:
        def __enter__(self):
            return _FakeResp()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _FakeCtx())
    args = type("A", (), {"file": str(f)})()
    assert _cmd_session_capture(args, "api-key", "http://api") == 0
    out = capsys.readouterr().out
    assert "Captured session: s-ok" in out


def test_cmd_session_capture_consents_by_inheritance(tmp_path, monkeypatch, capsys):
    """#4276 acceptance: a capture-driving test is correct by INHERITANCE.

    There is deliberately NO ``monkeypatch.setenv("TORTOISE_CAPTURE", ...)``
    in this test body — the only consent in force is the suite-wide autouse
    fixture in ``tests/conftest.py``. Before #4276 a new test written the way
    main's capture tests are written (credential present, consent assumed)
    declined with "session capture requires explicit consent" and had to be
    repaired by hand; after it, it passes as written.

    Two directions, both must hold. Delete the conftest fixture and the
    precondition below REDs (the inheritance is gone). Leave the fixture in
    place but make the gate FAIL OPEN and it is instead the decline matrix in
    ``tests/test_capture_consent.py`` that REDs — the privacy direction, which
    is the one that must not be masked by a suite-wide grant.
    """
    import json

    from tortoise.__main__ import _cmd_session_capture, _parse_transcript
    from tortoise.capture_consent import capture_consent_enabled

    # No setenv for consent: this IS the inheritance under test.
    assert capture_consent_enabled() is True, (
        "the suite-wide capture consent (#4276) was not inherited — a new "
        "capture-driving test must not have to opt in per-test")

    # #3963: spool isolation (NOT consent — it is where the LOCAL spool writes).
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    f = tmp_path / "transcript.txt"
    f.write_text("User: we decided to ship it\nAssistant: agreed\n")
    assert _parse_transcript(f.read_text())

    payload = {"session_id": "s-inherited", "extraction_mode": "llm:mock",
               "extraction_provider": "mock", "extracted": 1,
               "points": [], "errors": [], "warnings": []}

    class _FakeResp:
        def read(self):
            return json.dumps(payload).encode()

    class _FakeCtx:
        def __enter__(self):
            return _FakeResp()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _FakeCtx())
    args = type("A", (), {"file": str(f)})()
    assert _cmd_session_capture(args, "api-key", "http://api") == 0
    assert "Captured session: s-inherited" in capsys.readouterr().out


def test_cmd_session_capture_replayed_is_not_reported_as_not_extracted(
        tmp_path, monkeypatch, capsys):
    """#4188 (review cycle 2): only the `no-provider` mode means "not
    extracted". A `replayed` receipt means the PRIOR capture SUCCEEDED — its
    memory points DO exist — so emitting the not-extracted line for it is a
    false statement about the session. The no-provider mode must still
    disclose it. (Mutation guard: the pre-fix `not mode.startswith("llm")`
    predicate printed "Extraction: replayed" and fails the first assert.)"""
    import json

    from tortoise.__main__ import _cmd_session_capture, _parse_transcript

    # #3682: capture is opt-in, so a test that drives the capture path must
    # consent explicitly (the credential alone no longer does).
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    # #3963: spool isolation (see the mode-error test above).
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(tmp_path / "receipts"))

    def _run(mode, tag):
        # A DISTINCT transcript per run. The session id is derived from the
        # transcript path and the spool is idempotent per session, so reusing
        # one file made the second run a dedup no-op ("Spooled session", on
        # stdout) that never reached the reporting path this test exists to
        # pin — the stderr assertion then passed for the wrong reason.
        f = tmp_path / f"transcript-{tag}.txt"
        f.write_text("User: we decided to ship it\nAssistant: agreed\n")
        assert _parse_transcript(f.read_text())
        payload = {"session_id": f"s-mode-{tag}", "extraction_mode": mode,
                   "extracted": 0, "points": [], "errors": [],
                   "warnings": []}

        class _FakeResp:
            def read(self):
                return json.dumps(payload).encode()

        class _FakeCtx:
            def __enter__(self):
                return _FakeResp()

            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen",
                            lambda req, timeout: _FakeCtx())
        capsys.readouterr()  # drain
        args = type("A", (), {"file": str(f)})()
        assert _cmd_session_capture(args, "api-key", "http://api") == 0
        return capsys.readouterr().err

    # a REPLAY: the prior capture succeeded — never claim "not extracted".
    assert "Extraction:" not in _run("replayed", "a")
    # a KEYLESS store: this IS the not-extracted state — must be disclosed.
    assert "Extraction: no-provider" in _run("no-provider", "b")
    # #4258: an EXTRACTION-DISABLED store — the team's setting, not the key —
    # is the SAME not-extracted state and must be disclosed under its own mode
    # (narrowing the store-only tuple back to no-provider only REDs this).
    assert "Extraction: extraction-disabled" in _run("extraction-disabled", "c")
    # #17656: a capture deferred by the graph_storage hard stop is the same
    # not-extracted state and must be disclosed, not reported as a success.
    assert "Extraction: deferred" in _run("deferred", "d")
    from tortoise import capture_backlog
    assert any(r.get("reason") == "deferred"
               for r in capture_backlog.sessions())


# ── #4258: the per-org "capture also extracts into memory" user setting ──────
# Owner ruling on #3892 (comment 5723832861 — user-configurable, default ON;
# reaffirmed by 5737715963): extraction into memory is a USER
# SETTING, default ON; the non-default is "store but don't extract". The setting
# is read per-org from onboarding_state.capture_extract, with absence reading ON
# (an older stored state must never silently mean OFF).


def test_capture_extract_absence_reads_on():
    """#4258 (proof a + the mutation guard for proof d): the per-org setting is
    read with an EXPLICIT ``True`` default — an older stored onboarding state
    (key absent) resolves ON, never OFF.

    MUTATION: changing the read to ``.get("capture_extract")`` (no default) or
    inverting its polarity makes THIS test RED.
    """
    import tortoise.hosted_api as ha_mod

    # an OLD stored state — no `capture_extract` key at all.
    assert ha_mod._capture_extract_enabled(
        {"org_id": "old-team"}, {"session_recording": True}) is True

    # an explicit OFF is honoured …
    assert ha_mod._capture_extract_enabled(
        {"org_id": "off-team"}, {"capture_extract": False}) is False

    # … and an explicit ON too.
    assert ha_mod._capture_extract_enabled(
        {"org_id": "on-team"}, {"capture_extract": True}) is True


def test_capture_extract_defaults_on_and_registered():
    """#4258: the key is registered in BOTH live default-state dicts (so a NEW
    org is default ON and the allowlist writer stops dropping it) and the PATCH
    model carries the field."""
    from tortoise.hosted_api import (
        _ALLOWED_STATE_KEYS,
        _ONBOARDING_DEFAULT_STATE,
        DEFAULT_ONBOARDING_STATE,
        OnboardingStatePatchRequest,
    )

    assert DEFAULT_ONBOARDING_STATE["capture_extract"] is True
    assert _ONBOARDING_DEFAULT_STATE["capture_extract"] is True
    # the allowlist is DERIVED from _ONBOARDING_DEFAULT_STATE, so asserting
    # capture_extract's membership here would be implied by the line above and
    # could never fail on its own. Assert the DERIVATION instead — that is the
    # property that actually keeps the PATCH writer from dropping the key.
    assert set(_ONBOARDING_DEFAULT_STATE.keys()) == _ALLOWED_STATE_KEYS
    assert "capture_extract" in OnboardingStatePatchRequest.model_fields


@pytest.mark.embedded_only  # mock extractor provides the points (docker lane's real S3 leg yields 0)
def test_capture_extract_off_stores_without_extracting(monkeypatch, client):
    """#4258 (proof b): with the setting OFF a capture still STORES the session
    and its turns (retrievable), runs NO extraction, and the receipt says so
    visibly under its OWN extraction_mode — never folded into "llm" (a false
    claim) or "no-provider" (a false reason).

    The provider IS available (the fixture's mock seam), so the setting is the
    ONLY reason extraction is skipped — this is the guard against routing the
    OFF state through the keyless "no-provider" branch.
    """
    import tortoise.hosted_api as ha_mod

    assert ha_mod._llm_provider_available() is True
    ha_mod._update_onboarding_state("test-team-722", capture_extract=False)

    marker = "extractoffproofzzq"
    conv = [{"role": "user",
             "content": f"we decided the {marker} capture stores but never extracts"}]
    r = client.post("/v1/sessions", json={"conversation": conv})
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    sid = body["session_id"]

    # (1) visible, truthful receipt under its OWN mode.
    assert body["extraction_mode"] == "extraction-disabled", body
    assert body["extracted"] == 0, body
    assert body["turns"] == 1, body
    assert body["errors"] == [], body
    warnings = " ".join(body["warnings"])
    assert "STORED" in warnings and "searchable" in warnings, warnings
    assert "capture_extract" in warnings, warnings

    # (2) it LANDED — the Session + its turn Point exist and are wired …
    sdk = ha_mod._make_sdk(namespace="test-team-722")
    proj = sdk._get_proj()
    wired = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point) RETURN count(t)",
        params={"sid": sid}).result_set
    assert wired[0][0] == 1, "the store-only capture must store its turn Point"
    # … and NO extracted (non-episodic) point was minted.
    extracted_rows = proj.g.query(
        "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE p.is_episodic IS NULL OR p.is_episodic = false RETURN count(p)",
        params={"sid": sid}).result_set
    assert extracted_rows[0][0] == 0, "OFF must mint no extracted points"

    # (3) the record is retry-eligible: capture_ok False + lane "disabled" (a
    # DISTINCT value from the keyless "none", #4258 — see
    # _CAPTURE_EXTRACTOR_LANES_RETRYABLE), so a LATER re-capture with
    # extraction back ON re-attempts (#2335 TRUE retry).
    st = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor",
        params={"sid": sid}).result_set[0]
    assert st[0] is False and st[1] == "disabled", st

    # (4) retrievable through the EXISTING read path while extraction is OFF —
    # proof (b) says "stored AND retrievable", so assert the REAL search rather
    # than the warning's own word "searchable".
    s = client.get("/v1/search", params={"q": marker})
    assert s.status_code == 200, s.text[:300]
    assert any(marker in (h.get("content") or "")
               for h in s.json()["results"]), s.json()


@pytest.mark.embedded_only  # mock extractor provides the points (docker lane's real S3 leg yields 0)
def test_capture_extract_on_extracts(monkeypatch, client):
    """#4258 (proof c): with the setting ON the capture ATTEMPTS extraction —
    the offline mock extractor runs (zero network, zero LLM spend) and mints at
    least one memory point.
    """
    import tortoise.hosted_api as ha_mod

    ha_mod._update_onboarding_state("test-team-722", capture_extract=True)
    r = client.post("/v1/sessions", json={"conversation": [
        {"role": "user", "content": "we decided to ship serve --http first"},
        {"role": "assistant",
         "content": "agreed, the website config is the root cause"},
    ]})
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body["extraction_mode"] == "llm:mock", body
    assert body["extracted"] >= 1, body


def test_capture_extract_is_per_org(monkeypatch, client):
    """#4258: the setting is PER-ORG — turning extraction off for one team must
    leave another team's default ON (never a per-graph or global flag).

    Driven through the REAL stored state (the same read the capture hot path's
    gate-resolution worker performs and hands to ``_capture_extract_enabled``),
    so this pins the per-org read path, not just the predicate.
    """
    import tortoise.hosted_api as ha_mod

    ha_mod._update_onboarding_state("test-team-722", capture_extract=False)
    off_state = ha_mod._get_onboarding_state("test-team-722")
    assert ha_mod._capture_extract_enabled(
        {"org_id": "test-team-722"}, off_state) is False
    # a different org, whose stored state lacks the key, still reads ON.
    on_state = ha_mod._get_onboarding_state("other-team-4258")
    assert ha_mod._capture_extract_enabled(
        {"org_id": "other-team-4258"}, on_state) is True


def test_store_only_lane_is_one_derivation():
    """#4258: BOTH writers of the Session lane derive from `_store_only_lane`,
    so the durable record and the #3129 abandoned marker cannot disagree. The
    user setting outranks the transient missing key when both hold."""
    from tortoise.hosted_api import _store_only_lane
    from tortoise.sdk import _CAPTURE_EXTRACTOR_LANE_DISABLED

    assert _store_only_lane(True, True) == "none"
    assert _store_only_lane(True, False) == _CAPTURE_EXTRACTOR_LANE_DISABLED
    assert _store_only_lane(False, False) == _CAPTURE_EXTRACTOR_LANE_DISABLED


def test_capture_extract_off_recapture_on_m2_is_not_called_keyless(
        monkeypatch, client):
    """#4258: the disabled store records lane "disabled", NOT "none" — so the
    M2-replay disclosure cannot diagnose a team whose key IS configured as
    "stored WITHOUT a provider key". Mutation guard: recording "none" for the
    disabled store (the pre-review overload) makes the first warning assert
    fire.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.sdk import (
        _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
        _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
    )

    # a provider IS available; the M2 lane is what makes the re-attempt refuse.
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    ha_mod._update_onboarding_state("test-team-722", capture_extract=False)
    marker = "m2disabledproofzzq"
    conv = [{"role": "user",
             "content": f"we decided the {marker} capture is store-only"}]

    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-hosted-m2-disabled"})
    assert r1.status_code == 200, r1.text[:400]
    assert r1.json()["extraction_mode"] == "extraction-disabled", r1.json()

    # re-capture the SAME session_id: on M2 the retry gate refuses, so it
    # replays.
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-hosted-m2-disabled"})
    assert r2.status_code == 200, r2.text[:400]
    body = r2.json()
    assert body["extraction_mode"] == "replayed", body
    warnings = " ".join(body["warnings"])
    assert _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING not in warnings, (
        "a configured-key, setting-disabled prior must never be diagnosed as "
        "keyless: " + warnings)
    assert _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING in warnings, (
        "the disabled prior must disclose its OWN reason + remedy: " + warnings)


@pytest.mark.embedded_only  # mock extractor provides the points (docker lane's real S3 leg yields 0)
def test_capture_extract_off_then_on_recapture_extracts(monkeypatch, client):
    """#4258: the disabled store (lane "disabled") is RETRY-ELIGIBLE — after
    the team turns extraction back ON, an explicit re-capture of the SAME
    session extracts on the #2335 TRUE-retry lane instead of replaying
    forever. Mutation guard: dropping `disabled` from
    `_CAPTURE_EXTRACTOR_LANES_RETRYABLE` REDs this test.
    """
    import tortoise.hosted_api as ha_mod

    ha_mod._update_onboarding_state("test-team-722", capture_extract=False)
    conv = [{"role": "user",
             "content": "we decided the recapture-after-on path extracts"}]
    r1 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-disabled-then-on"})
    assert r1.json()["extraction_mode"] == "extraction-disabled", r1.json()

    ha_mod._update_onboarding_state("test-team-722", capture_extract=True)
    r2 = client.post("/v1/sessions", json={
        "conversation": conv, "session_id": "s-disabled-then-on"})
    body = r2.json()
    assert body["extraction_mode"] not in ("extraction-disabled", "replayed"), (
        "turning extraction back on + re-capturing must re-attempt, not replay: "
        + str(body))
    assert body["extraction_mode"] == "llm:mock", body
    assert body["extracted"] >= 1, body


def test_capture_extract_off_with_no_provider_discloses_both(
        monkeypatch, client, no_provider_keys):
    """#4258 + #3892: when extraction is OFF **and** no provider key is present,
    BOTH reasons are true — the receipt keeps the `no-provider` mode (a missing
    key is the harder blocker) but must ALSO carry the extraction-disabled
    warning, so the user's own setting never vanishes from the disclosure.

    Mutation guard: reverting the additive warning to
    `warnings=[_CAPTURE_NO_PROVIDER_WARNING]` REDs this test. The control
    (extraction ON, still keyless) proves the warning is NOT emitted when only
    the key is missing.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise.sdk import (
        _CAPTURE_EXTRACTION_DISABLED_WARNING,
        _CAPTURE_NO_PROVIDER_WARNING,
    )

    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    assert ha_mod._llm_provider_available() is False

    def _post(marker):
        r = client.post("/v1/sessions", json={"conversation": [
            {"role": "user",
             "content": f"we decided the {marker} capture holds both reasons"}]})
        assert r.status_code == 200, r.text[:400]
        return r.json()

    # OFF setting + no key ⇒ both warnings, mode stays no-provider.
    ha_mod._update_onboarding_state("test-team-722", capture_extract=False)
    body = _post("bothreasonsproofzzq")
    assert body["extraction_mode"] == "no-provider", body
    assert _CAPTURE_NO_PROVIDER_WARNING in body["warnings"], body["warnings"]
    assert _CAPTURE_EXTRACTION_DISABLED_WARNING in body["warnings"], (
        "the user's OFF setting must be disclosed even when the key is missing")

    # the DURABLE lane names the setting, not the transient key (#4258): the
    # replay disclosure reads this value, so a later key-added re-capture must
    # still be diagnosed as setting-disabled, never as keyless.
    sdk = ha_mod._make_sdk(namespace="test-team-722")
    lane = sdk._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_extractor",
        params={"sid": body["session_id"]}).result_set[0][0]
    assert lane == "disabled", lane

    # control: extraction ON + still keyless ⇒ ONLY the no-provider reason.
    ha_mod._update_onboarding_state("test-team-722", capture_extract=True)
    ctrl = _post("onlykeymissingproofzzq")
    assert ctrl["extraction_mode"] == "no-provider", ctrl
    assert _CAPTURE_NO_PROVIDER_WARNING in ctrl["warnings"], ctrl["warnings"]
    assert _CAPTURE_EXTRACTION_DISABLED_WARNING not in ctrl["warnings"], (
        "with extraction ON there is one reason — the setting is not off")


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8818: the deterministic refusal pin for this module's client seam.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. The converted ``client`` reads
    two routes — ``POST /v1/sessions`` and ``GET /v1/search`` — and neither is
    exempt from the bound; the sessions route is the one this pin drives. The
    plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).
    """
    from fastapi.testclient import TestClient

    from tests._verdict import verdict_client
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT, app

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
