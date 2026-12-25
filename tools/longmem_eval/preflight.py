"""M2 pre-flight API gate (#1523, epic #1509): billing probe + 4xx fail-fast.

One realistic completion per model BEFORE the 500-Q loop starts — judge key
presence (config-only, fastest fail), extractor billing probe (S1-sized, so a
mid-run 402 is provably a BALANCE problem rather than a per-request cap),
reader ping, judge ping. Any fatal-class result aborts the run with an
aggregated, actionable message (E2E-2: a run cannot silently degrade).

⛔ **A fatal result must ESCAPE the model to be seen here, and since #16050 a
failover-capable wrapper does not let a BILLING refusal escape.** The probe
call goes through `RoutingModel` on the production path, so a bare 402, or a
403 carrying a key-limit body, on the primary is served by the configured
backup and the probe reports `ok` with `route` naming the lane that actually
answered (see `ping_model`). A 401 or a signature-less 403 still escapes and
stays fatal. The gate
therefore certifies "the extractor lane can complete a request" — which is
true — rather than "the primary's balance is funded"; the operator learns
about the empty primary from the `PROVIDER_BILLING_EXHAUSTED` alert the
wrapper files, not from this gate. With NO backup configured the refusal still
escapes and stays fatal, which is the shape the 402/403 abort below pins.

Error-class taxonomy: CONSUMED from P2 (#1530) — ``tortoise/model_adapters.py``
is the single source (the M2 plan's provisional-copy hedge is obsolete since
P2 landed). Contract pinned here per the plan's Step 1:
    classify_llm_error(exc) -> LlmErrorClass; fatal = 401/402/403 (urllib
    HTTPError status / requests response.status_code) + config-4xx (400/404/
    unknown 4xx → FATAL_CONFIG); transient = 429/5xx/Timeout/URLError/
    connection. ``is_fatal`` = FATAL + FATAL_CONFIG (abort, never retry);
    ``is_transient`` = TRANSIENT + UNKNOWN (retry / failover-eligible).
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/longmem_eval/preflight.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python -m tools.longmem_eval.preflight`"
    )

import os
import time
from typing import Any

# M2 imports the taxonomy module directly — no provisional copy (D1 hedge
# obsolete; P2 #1530 landed the production module).
from tortoise.ingest import _PROVIDERS
from tortoise.model_adapters import (
    LlmErrorClass,
    classify_llm_error,
)

# ── S1-shaped billing probe (D3) ──────────────────────────────────────────
# The extractor ping IS the billing probe: one completion shaped like a real
# S1 story-digest call (mirrors S1_TMPL's digest instruction at ~1/10 scale
# — see tortoise/extractor_v2.py) through the extractor model's provider.
# If the probe succeeds, a mid-run 402 is a BALANCE problem — FATAL and
# aborting when no backup lane is configured, and served by the configured
# backup when one is (#16050, which also means the probe reports `ok` with
# `route` naming the backup);
# if the provider rejects S1-shaped requests (per-request cap, content
# filter, wrong model id), the probe fails with a config error distinct from
# 402 — the operator sees which before spending a run. Token budgets are
# asserted by test_billing_probe_is_s1_shaped (system <= 2000 / user <= 500).
# The PROBE_SYSTEM constant is PRODUCT-owned now (#1987 Task 1 — moved to
# tortoise/reader.py); this module re-exports it so the preflight gate and
# LLMReader.ping stay on the exact shipped text.
from tortoise.reader import PROBE_SYSTEM

from .reader import _parse_model_spec

PROBE_USER = (
    "user: I think we should go with the apartment near the park — it's "
    "closer to the office and the rent fits the budget.\n"
    "assistant: That sounds reasonable. Let's also check the weekday "
    "commute time.\n"
    "user: Yes, and if the commute is under 30 minutes, I'm ready to sign."
)


class PreflightError(Exception):
    """The pre-flight gate failed — one or more fatal-class checks.

    ``checks`` carries the full per-check dict list (aggregated, so the
    operator fixes keys once, not iteratively); the message lists every
    failing check with its detail.
    """

    def __init__(self, checks: list[dict[str, Any]]):
        self.checks = checks
        self.failures = [c for c in checks if c.get("status") == "fatal"]
        lines = [f"  - {c.get('what', '?')}: {c.get('detail') or c.get('status')}"
                 for c in self.failures]
        super().__init__("pre-flight failed:\n" + "\n".join(lines))


class FatalProviderError(PreflightError):
    """A mid-run LLM call hit a fatal-class error (401/402/403 or config-4xx).

    Raised by the run-loop guard in ``run_evaluation`` — the run ABORTS
    instead of recording a per-question failure and silently degrading for
    the rest of the 500-Q run (E2E-2). ``run_main`` catches it for a clean
    non-zero exit.
    """

    def __init__(self, *, where: str, exc: BaseException,
                 qid: str | None = None):
        self.where = where
        self.exc = exc
        self.qid = qid
        msg = f"fatal provider error in {where}"
        if qid:
            msg += f" (question {qid})"
        msg += f": {type(exc).__name__}: {exc}"
        super().__init__([{"what": where, "status": "fatal", "detail": msg}])


def _adapter_meta(model: Any, attr: str) -> Any:
    """Resolve an identity attribute through a routing wrapper (the extractor
    model may be a RoutingModel whose adapters carry id/provider/key_env) and
    the reader/judge wrappers (which expose ``model_id`` rather than ``id``)."""
    v = getattr(model, attr, None)
    if v is None:
        v = getattr(getattr(model, "primary", None), attr, None)
    if v is None and attr == "id":
        v = getattr(model, "model_id", None)
    return v


def _serving_route(model: Any) -> str | None:
    """The lane that ANSWERED the most recent call (#16050).

    Resolution order, and exactly what each step guarantees:

    * ``last_route`` — the wrapper's own "route of the most recent call". It is
      assigned on the SUCCESS path of ``_call`` (after the handler that
      re-raises), so on a FAILING call it names the last lane that ANSWERED —
      never the lane that raised; for the failing lane itself, read the
      exception, not this field.
    * ``route`` — the wrapper's ACTIVE route. A routing wrapper flips it forward
      on failover and NEVER restores it on this instance (``_call`` assigns it
      only in its ``if failover:`` arm), so alone it goes stale for every later
      primary-served call — the half-open probe is just the case this field is
      most often asked about. It is consulted because ``RotatingModel`` has one
      and no ``last_route``.
    * ``provider`` — the configured primary (or a bare adapter's own provider),
      which IS the lane such an object calls.

    ``None`` only when none of the three resolves to a truthy value — a
    property-less stub, not a reader wrapper (``ask_lane._LockedReader``
    forwards all three).
    """
    for attr in ("last_route", "route", "provider"):
        v = _adapter_meta(model, attr)
        if v:
            return str(v)
    return None


def ping_model(model: Any, *, what: str) -> dict[str, Any]:
    """One realistic completion via the model's public interface.

    Dispatch (D2): reader/judge wrappers expose ``ping(probe)``; the
    extractor adapter's ``complete(system=, user=)`` IS the ping interface.
    Returns ``{"what", "model_id", "provider", "route", "key_env",
    "status", "latency_ms", "detail"}`` with ``status`` in ok | fatal |
    transient.
    Fatal-class results (401/402/403 + config-4xx, per the P2 taxonomy) are
    included in the gate's aggregate failure list; transient results are
    recorded but do NOT fail the gate (the run's per-question backoff
    handles transients later).

    Exported for P2's capture-path warm-up wiring (D5): on provider
    selection before capture extraction, P2 calls
    ``ping_model(provider_adapter, what="capture-extraction")`` — a
    fatal-class result surfaces through P1's fail-closed contract, never
    retried as transient, never ignored.

    ⛔ **#16050 — what a passing probe proves.** The call goes through whatever
    wrapper it is handed, and the production path hands it the 2-provider
    ``RoutingModel``. Since the billing failover widened, a primary HTTP 402 is
    ABSORBED there: the probe returns ``ok`` and ``route`` names the lane that
    served (``openrouter``), while ``provider`` stays the CONFIGURED primary.
    That is the correct verdict (the lane works) and it must not be read as
    "the primary's balance is funded" — the operator alert covers that. With no
    backup configured the refusal escapes and stays fatal.

    ``route``'s meaning is per shape, and each shape states only what it can
    guarantee:

    * **``ok``** — :func:`_serving_route`, i.e. ``last_route`` (the wrapper's own
      "route of the most recent call") before the active ``route``. ``route``
      alone is stale because a routing wrapper flips it forward on failover and
      NEVER restores it on the instance, so it keeps naming the old backup for
      every later primary-served call — the half-open probe is just the case
      this field is most often asked about.
    * **``fatal``/``transient``** — ``RoutingModel.last_error_provider`` (set in
      ``_call``'s handler, the only place that knows which adapter raised),
      falling back to :func:`_serving_route` for objects that expose neither. A
      refusal from the BACKUP would otherwise be attributed to the configured
      primary — pointing an operator at the wrong lane to re-key.

    ⚠️ **Scope of the fatal-shape attribution, stated rather than implied:** it is
    EXACT for ``RoutingModel`` — the 2-key production path this change is about —
    and APPROXIMATE elsewhere. A ``RotatingModel`` (>= 3 configured providers)
    has no ``last_error_provider`` and updates ``route`` only on success, so a
    refusal there is attributed to whichever lane it is active on, which may not
    be the leg that raised. Do not read this field as exact on a rotation pool
    until ``RotatingModel`` records its raising lane.

    Pinned by ``test_preflight_probe_through_the_router_absorbs_a_primary_402``
    (both shapes) and ``test_preflight_probe_names_the_primary_again_after_a_failover``.
    """
    t0 = time.monotonic()
    try:
        if hasattr(model, "ping"):
            model.ping(PROBE_USER)
        else:
            model.complete(system=PROBE_SYSTEM, user=PROBE_USER)
    except Exception as e:  # noqa: BLE001, RUF100 — classify, don't guess
        cls = classify_llm_error(e)
        status = ("fatal" if cls in (LlmErrorClass.FATAL,
                                     LlmErrorClass.FATAL_CONFIG)
                  else "transient")
        return {
            "what": what,
            "model_id": _adapter_meta(model, "id"),
            "provider": _adapter_meta(model, "provider"),
            # The leg that RAISED. ``_serving_route`` reads the wrapper's own
            # "route of the most recent call", which is still the last SUCCESS —
            # so on a refusal from the fallback it would name a lane that did not
            # raise. ``RoutingModel.last_error_provider`` (#16050) is set in
            # ``_call``'s handler, the only place that knows which adapter raised;
            # ``_serving_route`` remains the fallback for objects exposing
            # neither (a bare adapter raising IS the lane).
            "route": (_adapter_meta(model, "last_error_provider")
                      or _serving_route(model)),
            "key_env": _adapter_meta(model, "key_env"),
            "status": status,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "detail": f"{type(e).__name__}: {e}",
        }
    return {
        "what": what,
        "model_id": _adapter_meta(model, "id"),
        "provider": _adapter_meta(model, "provider"),
        # #16050: the lane that ACTUALLY answered. A routing wrapper's
        # ``provider`` is the CONFIGURED primary, so without this a probe served
        # by the backup would report the configured primary and look identical
        # to a funded primary. Resolved through `last_route` (see
        # `_serving_route`) so a probe that returns to the primary after a
        # failover does not keep naming the backup.
        "route": _serving_route(model),
        "key_env": _adapter_meta(model, "key_env"),
        "status": "ok",
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "detail": "",
    }


def check_judge_key(judge: Any) -> dict[str, Any]:
    """Explicit judge-key presence check (config-only, no network).

    Resolves the judge's provider from its model spec (e.g.
    ``openai:gpt-4o-2024-08-06`` → ``OPENAI_API_KEY``,
    ``deepseek:deepseek-v4-flash`` → ``DEEPSEEK_API_KEY``) and verifies the env
    var is set. The detail message names the expected key env var verbatim
    (E2E-2's "judge key absent → pre-flight aborts with a clear message").

    ``route`` is ``None`` on every shape here: this check makes NO call, so
    there is no serving lane to name. The key is present for a uniform schema
    across ``run_preflight``'s ``checks`` (a caller may read it on any row).
    """
    # #2976: a transport-free judge (the deterministic variant-aware
    # containment instrument) has no provider and no key to verify — demanding
    # one would make the keyless ceiling reproduction impossible.
    if getattr(judge, "no_transport", False):
        return {
            "what": "judge-key",
            "model_id": getattr(judge, "model_id", "deterministic"),
            "provider": None,
            "route": None,
            "key_env": None,
            "status": "ok",
            "latency_ms": 0.0,
            "detail": "no transport (deterministic judge)",
        }
    spec = (getattr(judge, "model_spec", None)
            or f"openai:{getattr(judge, 'model_id', 'gpt-4o-2024-08-06')}")
    if spec.lower().startswith("decision:"):
        from tortoise import s2_decision_seam as seam

        rest = spec[len("decision:"):].strip()
        d_provider, d_model = (
            (rest.split(":", 1)[0].strip(), rest.split(":", 1)[1].strip() or None)
            if ":" in rest else (rest, None)
        )
        try:
            d_spec = seam.resolve_provider(d_provider, model=d_model)
        except ValueError as exc:
            return {
                "what": "judge-key",
                "model_id": spec,
                "provider": f"decision:{d_provider}",
                "route": None,
                "key_env": None,
                "status": "fatal",
                "latency_ms": 0.0,
                "detail": str(exc),
            }
        key_env = d_spec.key_envs[0] if d_spec.key_envs else None
        if d_spec.needs_key and not seam._api_key(d_spec):
            return {
                "what": "judge-key",
                "model_id": f"decision:{d_spec.name}/{d_spec.model}",
                "provider": f"decision:{d_spec.name}",
                "route": None,
                "key_env": key_env,
                "status": "fatal",
                "latency_ms": 0.0,
                "detail": f"judge key missing: {d_spec.key_envs} (judge model {spec})",
            }
        return {
            "what": "judge-key",
            "model_id": f"decision:{d_spec.name}/{d_spec.model}",
            "provider": f"decision:{d_spec.name}",
            "route": None,
            "key_env": key_env if d_spec.needs_key else None,
            "status": "ok",
            "latency_ms": 0.0,
            "detail": "" if d_spec.needs_key else "local/keyless decision provider",
        }
    provider, model_id = _parse_model_spec(spec)
    provider = provider or "openai"  # the judge's canonical default provider
    key_env = _PROVIDERS[provider][1] if provider in _PROVIDERS else "OPENAI_API_KEY"
    if not os.environ.get(key_env):
        return {
            "what": "judge-key",
            "model_id": model_id,
            "provider": provider,
            "route": None,
            "key_env": key_env,
            "status": "fatal",
            "latency_ms": 0.0,
            "detail": f"judge key missing: {key_env} (judge model {spec})",
        }
    return {
        "what": "judge-key",
        "model_id": model_id,
        "provider": provider,
        "route": None,
        "key_env": key_env,
        "status": "ok",
        "latency_ms": 0.0,
        "detail": "",
    }


def run_preflight(*, reader: Any, judge: Any, extractor_model: Any = None,
                  mock: bool = False, retrieval_only: bool = False
                  ) -> dict[str, Any]:
    """Run the four pre-flight checks and aggregate (D2 order).

    1. judge key presence (config-only, fastest fail)
    2. extractor billing probe (S1-sized, D3 — skipped when the run has no
       extractor model, i.e. deterministic ingest)
    3. reader ping
    4. judge ping

    All checks run and results aggregate BEFORE raising — the operator fixes
    keys once, not iteratively. Any fatal-class result → ``PreflightError``
    listing every failure. ``mock=True`` → no-op (the ``--mock`` run has no
    keys and no network).

    #8486 F3: ``retrieval_only=True`` skips the READER and JUDGE checks — a
    retrieval-only run invokes neither, so there is no call to gate and no
    credential to demand. Gating it on a reader/judge key made the official
    ``recall_all@5`` unmeasurable without paying for a call the run does not
    make.

    It does NOT skip the EXTRACTOR check. Extraction is a third, separately
    billed lane and it is gated on ``ingest_mode == "v2"`` ALONE (never on
    ``retrieval_only``), so ``--retrieval-only --ingest-mode v2`` still pays
    for it — and this probe is that lane's only presence/billing gate
    (``_build_cli_extractor_model`` checks no key). Returning early here would
    move a missing or capped extractor key from a fast pre-flight failure to a
    per-question failure after the dataset load and the embedder gate, which
    is the exact failure mode D2 exists to prevent. When the run has no
    extractor model (deterministic ingest) nothing paid happens at all, and
    the gate is genuinely a no-op.
    """
    if mock:
        return {"status": "skipped", "mock": True,
                "checks": [], "detail": "mock mode — no API gate"}
    if retrieval_only:
        if extractor_model is None:
            return {"status": "skipped", "mock": False,
                    "retrieval_only": True, "checks": [],
                    "detail": "retrieval-only — no reader/judge call to gate "
                              "and no extractor (deterministic ingest)"}
        checks_ro: list[dict[str, Any]] = [
            ping_model(extractor_model, what="extractor-billing-probe")]
        fatal_ro = [c for c in checks_ro if c.get("status") == "fatal"]
        if fatal_ro:
            raise PreflightError(checks_ro)
        return {"status": "ok", "mock": False, "retrieval_only": True,
                "checks": checks_ro,
                "detail": "retrieval-only — extractor lane gated; the "
                          "reader/judge make no call"}
    checks: list[dict[str, Any]] = [check_judge_key(judge)]
    if extractor_model is None:
        checks.append({
            "what": "extractor-billing-probe", "model_id": None,
            "provider": None, "route": None, "key_env": None,
            "status": "skipped",
            "latency_ms": 0.0,
            "detail": "no extractor model (deterministic ingest)",
        })
    else:
        checks.append(ping_model(extractor_model, what="extractor-billing-probe"))
    checks.append(ping_model(reader, what="reader"))
    checks.append(ping_model(judge, what="judge"))
    fatal = [c for c in checks if c.get("status") == "fatal"]
    if fatal:
        raise PreflightError(checks)
    return {"status": "ok", "mock": False, "checks": checks,
            "detail": f"{len(checks)} checks passed"}


def format_preflight(preflight: dict[str, Any] | None) -> str:
    """One-line gate status for the run summary (visible in stdout)."""
    if not preflight:
        return "pre-flight gate:           n/a"
    status = preflight.get("status", "n/a")
    detail = preflight.get("detail") or ""
    line = f"pre-flight gate:           {status}"
    if detail:
        line += f" — {detail}"
    return line


# Keep the module importable with zero side effects when used standalone.
if __name__ == "__main__":  # pragma: no cover
    print(format_preflight(run_preflight(
        reader=None, judge=None, extractor_model=None, mock=True)),
        file=sys.stdout)
