"""Template-based NL→Cypher graph analysis (the `analyze()` engine).

⛔ NO LIVE DOOR. `analyze()` was fronted by the MCP tool `tortoise_analyze`, which
#11609 batch 1 ARCHIVED (no destination in the approved surface) — and it has no
other door: it is not a `TortoiseSDK` method, no CLI verb calls it, no REST route
calls it, and outside `tests/` its only importer is the archived handler. Do not
describe it as "still live for SDK/CLI callers": it is not. The follow-up —
archive the engine too, or re-open a door — is OPEN and owner-gated, filed as #12480.

What keeps this module in the product is its HELPERS, which live code imports —
and THIS LIST IS THE DEPENDENCY MAP, so keep it exhaustive:

- `_bfs_select_operators` — `tortoise/sdk.py` (`TortoiseSDK._select_subgraph`, whose
  `compute_confidence` is the public caller: the SDK is a module consumer even
  though it is not a door), `tortoise/dream.py`, and the `graph-scripts/`
  diagnostics (`graph-diagnostics.py`, `parity_sample.py`, `dream-scale-bench.py`)
- `_stale_first_claims`, `_stale_first_count_stamped` — `tortoise/dream.py`
  (`Dreamer.dream_window`'s stale-first scheduler, reached from
  `TortoiseSDK.dream(mode="stale-first")`; a FUNCTION-LEVEL import, so nothing
  fails until that pass runs) and `graph-scripts/dream-scale-bench.py`
- `mean_grounding`, `grounding_snapshot` — `tortoise/mining.py`
- `_LLM_PROVIDERS` — `tortoise/hosted_api.py`

Any lane that considers archiving or moving this module must re-derive that list
with an AST sweep (a single-line `grep` misses the multi-name imports above):
`rg -n "from .analyze import|from tortoise.analyze import" --glob '!archive/**'`
over the package and `graph-scripts/`. An omission here is how a restore or an
archive breaks `compute_confidence` or `dream(mode="stale-first")`.
Template Cypher + LLM for intent classification and result synthesis.
No LLM-Cypher generation (rejected: 61% accuracy, 40% silent errors).
"""
from __future__ import annotations  # noqa: I001

import json, os, re  # noqa: E401
from typing import Any

from .live import (
    _live_only,
    _terminal_excluded,
    epistemic_disjunction,
    epistemic_labels_of,
    epistemic_sweep,
    is_definitional_measurement_predicate,
)
from .search_engine import (  # #11702: the ONE vocabulary
    belief_mean_cypher,
    belief_mirror,
    belief_mirror_cypher,
    numeric_operand,
    beta_variance_cypher,
    ep_has_belief_cypher,
    ep_width_cypher,
)


# #11702: THE belief-value expression for the analyze templates -- the served
# `n.confidence` mirror first, the persisted alpha/beta mean as the fallback,
# and `null` when neither exists. Specified ONCE here so the templates cannot
# drift from each other or from `annotate_ep_batch` / the rankers (the
# coalesced 0.5 this replaces was the fabrication #11702 removes).
#
# ⛔ The fallback is **null**, never 0.5 (#11702, §6.3). A `CASE ... ELSE 0.5`
# arm cannot tell a stored (α, β) = (0, 0) from "no columns at all" — both sum
# to 0.0 — so it handed a never-measured claim a neutral coin flip and
# `ORDER BY conf DESC` then ranked it ABOVE a measured 0.10 claim.
#
# The presence gate is `ep_has_belief_cypher`, the SHARED predicate — never a
# private sum written here. A local sum is how this file leaked a second
# presence rule: it called a HALF pair (`posterior_beta` alone) a belief, and
# the `coalesce(…, 1.0)` default answered `1/4` for it while the other six
# surfaces said `absent`. Gating on the shared predicate makes that drift
# impossible. A template that must EXCLUDE an absent belief instead gates its
# WHERE on the same predicate (`disagreement`/`consensus`); one that
# deliberately admits it reports `null` and orders it LAST
# (`_order_by_belief`), which is the same refusal the rankers make.
#
# ⛔ `toFloat` on EVERY operand is load-bearing, not decoration. FalkorDB's `/`
# is INTEGER division when both operands are integers (unlike Python), so a
# prior stored as ints — `update_point(posterior_alpha=9, posterior_beta=1)`
# accepts and stores exactly that — computed `9/10 = 0` and the claim rendered
# `confidence: 0.00`, ranking BELOW a 0.10 claim and failing its own belief
# floor. The expressions this replaced (`most_uncertain`/`trends`) carried the
# guard; it must not be lost again.
_BELIEF = (
    "CASE WHEN " + ep_has_belief_cypher("{a}") + " "
    # #11702 cycle 16: the MIRROR is coerced too. Uncoerced, a stored
    # `update_point(confidence="abc")` put the raw string on the wire and
    # `float(r[2])` below raised ValueError, which `analyze()`'s blanket
    # `except` rendered as the ANSWER — "Formatting error: …" — for a
    # question the graph could still answer (measured on `most_uncertain`).
    "  THEN coalesce(" + belief_mirror_cypher("{a}.confidence") + ", "
    "    " + belief_mean_cypher(
        "coalesce({a}.posterior_alpha, {a}.ep_alpha, 1.0)",
        "coalesce({a}.posterior_beta, {a}.ep_beta, 1.0)") + ") "
    "  ELSE null END"
)


def _belief(alias: str) -> str:
    """The belief expression for one alias (see `_BELIEF`)."""
    return _BELIEF.format(a=alias)


def _order_by_belief() -> str:
    """`ORDER BY` clause: highest belief first, an ABSENT belief (`null`) LAST.

    The explicit `CASE` is required, not decorative: Cypher sorts `null` as the
    largest value, so a bare `ORDER BY conf DESC` puts a never-measured claim at
    the TOP — the same inversion the multiplicative identity caused in
    StateRanker, one layer down. Specified once so the four ranking templates
    cannot drift apart.
    """
    return "ORDER BY CASE WHEN conf IS NULL THEN 1 ELSE 0 END, conf DESC"


# ═══════════════════════════════════════════════════════════════════
# Template Registry
# ═══════════════════════════════════════════════════════════════════

TEMPLATES: dict[str, dict] = {
    "disagreement": {
        "triggers": ["disagree", "conflict", "oppose", "contradict", "tension", "contested"],
        "description": "Find NAND conflicts between high-confidence claims",
        "subgraph_vars": ["a", "b"],
        "cypher": f"""
            MATCH (a:Point)<-[:NAND]-(op:Point {{op_type:"NAND"}})-[:NAND]->(b:Point)
            WHERE a.id <> b.id
              AND a.is_operator = false
              AND b.is_operator = false
              // #11702: admission is the shared PRESENCE predicate, and the bar
              // is compared against each claim's OWN belief -- never a
              // fabricated 0.5, and never a bare-mirror test either (a claim
              // whose belief lives only in its posterior is exactly the
              // population `ep_has_belief_cypher` exists to keep).
              AND {ep_has_belief_cypher('a')}
              AND {ep_has_belief_cypher('b')}
              AND {_belief('a')} > 0.45
              AND {_belief('b')} > 0.45
            RETURN a.id, a.content, {_belief('a')} as a_conf,
                   b.id, b.content, {_belief('b')} as b_conf
            ORDER BY a_conf DESC LIMIT $limit
        """,
        "format": lambda rows: _format_pairs(rows, "conflict"),
    },
    "strongest_for": {
        "triggers": ["strongest", "best argument", "most support", "evidence for", "supports"],
        "description": "Find claims supporting a target via IMPL chains, ranked by confidence",
        "subgraph_vars": ["supporter"],
        # #6871: the operator's typed edges ARE its input set — idx 0 is the
        # operator's SOURCE, idx >= 1 its targets — so "the claim supporting a
        # target" is the idx=0 endpoint and the supported claim is an idx>=1
        # one. Without the two role guards a plain identity guard
        # (target.id <> supporter.id) also matches INVERSELY — the operator's
        # own source served as the SUPPORTER of a target: querying the source
        # returned the target as its supporter, and `tortoise_analyze` answered
        # with the claim's own hypothesis as its evidence.
        "cypher": f"""
            MATCH (supporter:Point)<-[r_in:IMPL]-(op:Point {{op_type:"IMPL"}})-[r_out:IMPL]->(target:Point)
            WHERE coalesce(r_in.idx, 0) = 0
              AND coalesce(r_out.idx, 0) >= 1
              AND target.id <> supporter.id
              AND target.content CONTAINS $entity
              // #11702: NO belief gate here. A supporter is admitted by the
              // IMPL edge (that IS the evidence); the old
              // `coalesce(supporter.confidence, 0.5) > 0.0` admitted everything
              // anyway, and the fabricated 0.5 only decided its RANK. A claim
              // with no persisted belief now reports `conf: null` and sorts
              // last, instead of being scored as a neutral coin flip — and is
              // still returned, unlike a bare-mirror test would do.
            RETURN supporter.id, supporter.content, {_belief('supporter')} as conf
            {_order_by_belief()} LIMIT $limit
        """,
        "format": lambda rows: _format_ranked(rows, "supporting"),
    },
    "counter_arguments": {
        "triggers": ["counter", "against", "objection", "contradicts", "opposes", "attack"],
        "description": "Find claims that contradict a target via NAND edges",
        "subgraph_vars": ["opponent"],
        "cypher": f"""
            MATCH (target:Point)<-[:NAND]-(op:Point {{op_type:"NAND"}})-[:NAND]->(opponent:Point)
            WHERE target.id <> opponent.id
              AND target.content CONTAINS $entity
              AND opponent.is_operator = false
              // #11702: the belief VALUE by the shared precedence -- a bare
              // `opponent.confidence` reports null for a claim whose belief is
              // persisted in its posterior.
            RETURN opponent.id, opponent.content, {_belief('opponent')} as conf
            {_order_by_belief()} LIMIT $limit
        """,
        "format": lambda rows: _format_ranked(rows, "counter"),
    },
    "consensus": {
        "triggers": ["consensus", "agree", "shared", "common ground", "everyone believes"],
        "description": "Find high-confidence claims with no NAND attacks (consensus)",
        "subgraph_vars": ["c"],
        "cypher": f"""
            MATCH (c:Point)
            WHERE c.is_operator = false
              // #11702: "consensus" is agreement among claims the graph has a
              // BELIEF for; the coalesced 0.5 let a never-measured claim in at
              // the 0.6 bar it was fabricating against.
              AND {ep_has_belief_cypher('c')}
              AND {_belief('c')} > 0.6
              AND NOT (c)<-[:NAND]-(:Point {{op_type:"NAND"}})
            RETURN c.id, c.content, {_belief('c')} as conf
            {_order_by_belief()} LIMIT $limit
        """,
        "format": lambda rows: _format_ranked(rows, "consensus"),
    },
    "most_uncertain": {
        "triggers": ["uncertain", "weakest", "least sure", "unknown", "unsure", "low confidence"],
        "description": "Find claims with lowest EP confidence or highest variance",
        "subgraph_vars": ["c"],
        # #2490: decayed terminals carry var 1/12 > the 0.04 contested bar and
        # would dominate "most uncertain" on include-terminal surfaces — the
        # shared live.py terminal predicate excludes them ("uncertain" is for
        # LIVE claims).
        # The WHERE is a FILTER — "this claim carries persisted EP state" —
        # not a measurement claim, so a #2199 declared baseline (prior-only)
        # is a legitimate candidate here: its variance is real and worth
        # ranking. The reported `conf`, however, must be the canonical belief
        # mean every other surface reads (#2206); `coalesce(c.confidence,0.5)`
        # reported 0.5 for a prior-only 0.75 claim — the residual #2206-class
        # divergence this fixes (#3415). The belief expression coerces with
        # toFloat: FalkorDB `/` is INTEGER division when both operands are ints
        # (unlike Python), so a prior persisted as ints (set_point_baseline(2,1),
        # or the legacy 49705bf6e tier_map) truncated 2/3 → 0 — worse than the
        # neutral fallback it replaced. Mirrors annotate_ep_batch's guard.
        "cypher": f"""
            MATCH (c:Point)
            WHERE c.is_operator = false
              AND {_terminal_excluded('c.status')}
              // #11702: the population gate is the PAIR, not the presence
              // predicate. Variance is COMPUTED from α/β, so it needs both
              // operands: gating on presence alone admitted a MIRROR-ONLY claim
              // (a real belief with no stored operands), whose `coalesce(…, 1.0)`
              // defaults then produced the MAXIMUM variance 1/12 and first
              // place on a "how uncertain are we" answer. A stored (0, 0) or a
              // HALF pair has no variance either, and `… > 0` excludes the
              // zero-total one.
              // #11702 cycle 13: the shared WIDTH rule in ONE import
              // (`ep_width_cypher`) instead of this file's own spelling of
              // pair-stored + non-negative + positive-total. That spelling was
              // correct and tested — and it was still a SECOND definition of a
              // rule whose copies drift (the drift is the defect #11702
              // removes one level up). Cycle 12 added the non-negativity here
              // after measuring `var: -0.2500` beside `conf: no belief`.
              AND {ep_width_cypher('c')}
            WITH c, coalesce(c.posterior_alpha, c.ep_alpha, 1.0) AS a,
                 coalesce(c.posterior_beta, c.ep_beta, 1.0) AS b
            // #11702 cycle 15: the WIDTH comes from the shared twin, not an
            // inline formula. `(a*b)/((a+b)^2*(a+b+1))` overflows to `inf/inf`
            // for a large pair and to `0/0` for a tiny one, and FalkorDB's
            // ORDER BY is not total over NaN — measured: `(1e200, 1e200)`
            // sorted FIRST with `var: nan`, and with two such rows the whole
            // list came back de-sorted, including rows with ordinary widths.
            WITH c, a, b, {beta_variance_cypher('a', 'b')} AS variance
            RETURN c.id, c.content, {_belief('c')} as conf, variance
            ORDER BY variance DESC LIMIT $limit
        """,
        "format": lambda rows: _format_uncertain(rows),
    },
    "evidence_chain": {
        "triggers": ["evidence for", "supports", "basis", "foundation", "backing", "chain"],
        "description": "Trace IMPL support chain back to root evidence for a claim",
        "subgraph_vars": ["evidence"],
        # #6871: same role guard as `strongest_for` above — the evidence is the
        # operator's idx=0 endpoint, the chained claim an idx>=1 one. Without
        # it, asking for the evidence chain of the SOURCE returned its own
        # targets as its foundation.
        "cypher": f"""
            MATCH (evidence:Point)<-[r_in:IMPL]-(op:Point {{op_type:"IMPL"}})-[r_out:IMPL]->(target:Point)
            WHERE coalesce(r_in.idx, 0) = 0
              AND coalesce(r_out.idx, 0) >= 1
              AND target.id <> evidence.id
              AND target.content CONTAINS $entity
              AND evidence.is_operator = false
              // #11702: the belief VALUE by the shared precedence, never a bare
              // mirror (a claim with a persisted posterior would report null).
            RETURN evidence.id, evidence.content, {_belief('evidence')} as conf
            {_order_by_belief()} LIMIT $limit
        """,
        "format": lambda rows: _format_chain(rows),
    },
    "trends": {
        "triggers": ["changed", "trend", "evolved", "over time", "history", "how has"],
        "description": "Show confidence changes by comparing node properties over time",
        "subgraph_vars": ["c"],
        # #2490: exclude decayed terminals from the confidence timeline (see
        # most_uncertain — the shared live.py terminal predicate). #3415: the
        # reported conf is the canonical belief mean (posterior→prior
        # coalesce, #2206), never the neutral 0.5 — a prior-only 0.75 claim
        # used to print conf=0.50 beside its own α=3/β=1 columns. toFloat on
        # the numerator mirrors annotate_ep_batch: FalkorDB integer division
        # would truncate an int prior mean (2/3 → 0) — see most_uncertain.
        "cypher": f"""
            MATCH (c:Point)
            WHERE c.content CONTAINS $entity
              AND {_terminal_excluded('c.status')}
              // #11702: this template PRINTS α/β, so it must print STORED ones:
              // `coalesce(…, 1.0)` printed `β=1.0` for a half pair that stores no
              // β at all, and `OR c.ep_alpha IS NOT NULL` admitted rows with no
              // complete pair. A mirror-only claim (a real belief with no stored
              // operands) is not a TIMELINE row — there is no α/β history to
              // show — and it is the only shape the presence predicate would add.
              // #11702 cycle 13: the shared WIDTH rule in ONE import
              // (`ep_width_cypher`) instead of this file's own spelling of
              // pair-stored + non-negative + positive-total. That spelling was
              // correct and tested — and it was still a SECOND definition of a
              // rule whose copies drift (the drift is the defect #11702
              // removes one level up). Cycle 12 added the non-negativity here
              // after measuring `var: -0.2500` beside `conf: no belief`.
              AND {ep_width_cypher('c')}
            WITH c, coalesce(c.posterior_alpha, c.ep_alpha, 1.0) AS a,
                 coalesce(c.posterior_beta, c.ep_beta, 1.0) AS b
            RETURN c.id, c.content, {_belief('c')} as conf,
                   a, b, c.createdAt
            ORDER BY c.createdAt DESC LIMIT $limit
        """,
        "format": lambda rows: _format_timeline(rows),
    },
    "grounding": {
        "triggers": ["grounded", "central", "important", "key", "pivotal", "core"],
        "description": "Find most central claims by PageRank grounding score",
        "subgraph_vars": ["c"],
        "cypher": """
            MATCH (c:Point)
            WHERE c.is_operator = false
              AND c.grounding IS NOT NULL
            RETURN c.id, c.content, c.grounding
            ORDER BY c.grounding DESC LIMIT $limit
        """,
        "format": lambda rows: _format_ranked(rows, "grounding"),
    },
}


# ═══════════════════════════════════════════════════════════════════
# Formatters
# ═══════════════════════════════════════════════════════════════════

def _format_pairs(rows: list, label: str) -> str:
    if not rows:
        return f"No {label}s found."
    lines = [f"{len(rows)} {label}(s) found:"]
    for r in rows[:10]:
        lines.append(f"  • \"{r[1][:80]}\" ({r[2]:.2f}) ⇎ \"{r[4][:80]}\" ({r[5]:.2f})")
    return "\n".join(lines)


def _format_ranked(rows: list, label: str) -> str:
    if not rows:
        return f"No {label} claims found."
    lines = [f"Top {label} claims:"]
    for i, r in enumerate(rows[:10], 1):
        try:
            conf = float(r[2])
            content = r[1][:80] if r[1] is not None else ""
        except (TypeError, ValueError, IndexError):
            conf = None  # non-numeric/missing confidence → degrade, don't crash
            content = (r[1][:80] if len(r) > 1 and r[1] is not None else "")
        val = f"  {i}. \"{content}\"" + (f" (confidence: {conf:.2f})" if conf is not None else "")
        lines.append(val)
    return "\n".join(lines)


def _format_uncertain(rows: list) -> str:
    if not rows:
        return "No uncertain claims found."
    lines = ["Most uncertain claims (highest variance):"]
    for i, r in enumerate(rows[:10], 1):
        # #11702: an absent belief renders as "no belief" instead of raising on
        # `f"{None:.2f}"` (the blanket `except` in `analyze()` would turn that
        # into an empty answer, which reads as "found nothing").
        conf_num = numeric_operand(r[2])
        conf_txt = (f"conf: {conf_num:.2f}"
                    if conf_num is not None else "no belief")
        # #11702 cycle 19: the WIDTH degrades too. A row whose variance is not a
        # number reached `f"{None:.4f}"` and raised, and `analyze()`'s blanket
        # handler answered the question with "Formatting error: …" — once for
        # the whole call, losing every other row with it. The width rule no
        # longer admits such a shape; this is the belt to that brace, because a
        # template is edited far more often than a reader.
        var_num = numeric_operand(r[3]) if len(r) > 3 else None
        var_txt = f"var: {var_num:.4f}" if var_num is not None else "no width"
        lines.append(f"  {i}. \"{r[1][:80]}\" ({conf_txt}, {var_txt})")
    return "\n".join(lines)


def _format_chain(rows: list) -> str:
    if not rows:
        return "No evidence chain found."
    lines = ["Evidence chain (ordered by confidence):"]
    for r in rows[:10]:
        # evidence_chain template returns 3 columns: id, content, conf
        try:
            conf = float(r[2])
            conf_txt = f" (conf: {conf:.2f})"
        except (TypeError, ValueError, IndexError):
            conf_txt = ""  # non-numeric/missing confidence → degrade, don't crash
        content = r[1][:80] if len(r) > 1 and r[1] is not None else ""
        lines.append(f"  \"{content}\"{conf_txt}")
    return "\n".join(lines)


def _format_timeline(rows: list) -> str:
    if not rows:
        return "No timeline data found."
    lines = ["Confidence timeline:"]
    for r in rows[:10]:
        ts = r[5][:10] if len(r) > 5 and r[5] else "?"
        # #11702: an absent belief is `null` — render it as "no belief" rather
        # than raising TypeError on `f"{None:.2f}"` (which the blanket
        # exception in `analyze()` would turn into a silently empty answer).
        conf_txt = (f"conf={float(r[2]):.2f}"
                    if len(r) > 2 and r[2] is not None else "no belief")
        # #11702 cycle 17: the OPERANDS are coerced too. The template returns
        # the raw coalesced columns, so a stored numeric-string pair reached
        # `f"{...:.1f}"` and raised — which `analyze()`'s blanket handler
        # renders as the ANSWER ("Formatting error: …") for a question the
        # graph could still answer. Same guard as `conf` beside it.
        alpha_txt = numeric_operand(r[3]) if len(r) > 3 else None
        beta_txt = numeric_operand(r[4]) if len(r) > 4 else None
        lines.append(
            f"  [{ts}] \"{r[1][:80]}\" "
            f"(α={alpha_txt:.1f}, β={beta_txt:.1f}, {conf_txt})"
            if alpha_txt is not None and beta_txt is not None else
            f"  [{ts}] \"{r[1][:80]}\" (no readable operands, {conf_txt})")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════
# Classification
# ═══════════════════════════════════════════════════════════════════

def classify(question: str) -> tuple[str, dict] | None:
    """Keyword match question to template pattern. Returns (name, params) or None."""
    q = question.lower()
    for name, tmpl in TEMPLATES.items():
        for trigger in tmpl["triggers"]:
            if trigger in q:
                # Extract entity parameter
                entity = _extract_entity(q, trigger)
                return name, {"entity": entity, "limit": 20}
    return None


def _extract_entity(question: str, trigger: str) -> str:
    """Extract entity name from question by removing trigger words and common phrases."""
    # Simple heuristic: remove the trigger and common surrounding words
    q = question.lower()
    # Remove common phrases
    for phrase in ["what is the", "what are the", "show me", "find", "tell me about",
                    "what claims", "which claims", "where is the", "how has"]:
        q = q.replace(phrase, "")
    # Remove the trigger word
    q = q.replace(trigger, "")
    # Remove common connector words
    for word in ["about", "for", "of", "the", "in", "on", "to", "that", "is", "are"]:
        q = re.sub(rf'\b{word}\b', '', q)
    # Clean up
    entity = ' '.join(q.split()).strip()
    return entity if entity else ""


# ═══════════════════════════════════════════════════════════════════
# LLM Integration (optional — keyword match handles 80% of queries)
# ═══════════════════════════════════════════════════════════════════

# #329: provider-key pairing — a key is ONLY ever sent to the provider that
# issued it. (The old code used `OPENAI_API_KEY or DEEPSEEK_API_KEY` and always
# POSTed to api.deepseek.com — the OpenAI key was exfiltrated to DeepSeek.)
#
# #4129: `deepseek-v4-flash` is RETIRED — api.deepseek.com answers 200 to it and
# silently serves `deepseek-flash`, so the id named was not the model that ran.
_DEEPSEEK_FLASH_IDS: tuple[str, ...] = ("deepseek-flash", "deepseek-v4-flash")


def _is_deepseek_flash_family(model_id: str) -> bool:
    """True for a DeepSeek flash-family id, dated builds included.

    Matched on the LAST path segment, so an OpenRouter route
    (``deepseek/deepseek-v4-flash``) is recognised, and deliberately NOT on a
    single literal: keying the #1790 thinking-disable on one exact id is what
    let a rename (``deepseek-v4-flash`` -> ``deepseek-flash``) silently
    re-enable thinking, with no failing test to say so.
    """
    tail = model_id.rsplit("/", 1)[-1]
    return any(tail == i or tail.startswith(i + "-") for i in _DEEPSEEK_FLASH_IDS)


_LLM_PROVIDERS: dict[str, tuple[str, str]] = {
    "DEEPSEEK_API_KEY": ("https://api.deepseek.com/v1/chat/completions", "deepseek-flash"),
    "OPENAI_API_KEY": ("https://api.openai.com/v1/chat/completions", "gpt-4o-mini"),
}
# Priority order when multiple keys are set (deepseek first — historical default).
_LLM_PROVIDER_PRIORITY: tuple[str, ...] = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY")


def llm_classify(question: str) -> tuple[str, dict] | None:
    """Use LLM to classify intent + extract params when keyword match fails.

    #329: picks the provider whose OWN env key is set; an empty-string key is
    treated as unset. The chosen key is only sent to its own provider's URL.
    Returns None (keyword-only fallback) when no key is set or the provider
    request fails — a provider outage never falls through to another provider
    (that would leak the wrong key too).
    """
    import urllib.request
    api_key = None
    provider_url = None
    provider_model = None
    for env_name in _LLM_PROVIDER_PRIORITY:
        candidate = os.environ.get(env_name)
        if candidate:  # non-empty string
            api_key, (provider_url, provider_model) = candidate, _LLM_PROVIDERS[env_name]
            break
    if api_key is None:
        return None  # fall back to keyword only

    try:
        body = {
            "model": provider_model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": LLM_PROMPT},
                         {"role": "user", "content": question}],
        }
        # #1790: the deepseek flash family reasons by DEFAULT (thinking: high)
        # and collapses into hidden reasoning tokens — disable thinking for the
        # flash family ONLY (OpenAI would 400 on the unknown param). Matched on
        # the FLASH FAMILY rather than one literal id: a single-literal gate goes
        # silently inert the moment the id is renamed (#4129), which re-enables
        # thinking with no failing test and no log line. A future pro entry in
        # _LLM_PROVIDERS must still NOT disable thinking.
        if _is_deepseek_flash_family(provider_model):
            body["thinking"] = {"type": "disabled"}
        body = json.dumps(body).encode()
        req = urllib.request.Request(
            provider_url,
            data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
            result = json.loads(data["choices"][0]["message"]["content"])
            return result.get("pattern"), result.get("params", {})
    except Exception:
        return None


LLM_PROMPT = """You classify questions about an epistemic graph. Output JSON:
{"pattern": "<name>", "params": {"entity": "...", "limit": 20}}

Available patterns:
- disagreement: "where is the disagreement/conflict?"
- strongest_for: "what supports/strongest evidence for X?"
- counter_arguments: "what contradicts/attacks X?"
- consensus: "what do we agree on?"
- most_uncertain: "what are we least sure about?"
- evidence_chain: "trace the evidence for X"
- trends: "how has X changed over time?"
- grounding: "what are the most central/important claims?"

Only output JSON. No other text."""


# ═══════════════════════════════════════════════════════════════════
# Subgraph Filter Injection
# ═══════════════════════════════════════════════════════════════════

def _inject_subgraph_filter(cypher: str, vars: list[str],
                            ids: set[str]) -> str:
    """Inject ID filter into Cypher WHERE clause for entity-scoped analysis."""
    if not vars:
        return cypher
    id_list = json.dumps(list(ids))
    filters = ' AND '.join(f'{v}.id IN {id_list}' for v in vars)
    return cypher.replace('WHERE ', f'WHERE {filters} AND ', 1)


# ═══════════════════════════════════════════════════════════════════
# Main API
# ═══════════════════════════════════════════════════════════════════

# A9 (epic #902, issue #1059): the selector traverses operator-less direct
# edges — probed by SENTINEL_A9 (plan §5.6/§7 capability-probe sentinels).
DIRECT_EDGE_TRAVERSAL = True


def _bfs_select_operators(proj, anchors: list[str], max_hops: int | None = 1,
                          rel_filter: str = "IMPL|NAND",
                          direction: str = "both",
                          include_draft: bool = False,
                          op_cap: int = 200,
                          stats: dict[str, Any] | None = None
                          ) -> tuple[set[str], set[tuple[str, str, str]]]:
    """BFS subgraph selection from anchor epistemic nodes — A9 return contract.

    Returns ``(operator_ids, factor_anchors)``:
      operator_ids  — operator Point IDs for the operator-mediated factors
      factor_anchors — DIRECT-EDGE factor anchors ``(src, tgt, type)`` — one
        per operator-less IMPL/NAND edge discovered in the traversal,
        DEDUPED by (src, tgt, type) regardless of BFS discovery direction
        (a bidirectional walk can discover the same edge from both
        endpoints; a double anchor would run the factor twice → wrong
        posteriors with green tests, §5.6 cycle-3).

    A9 traversal (epic #902 §5.6): the selector ALSO walks operator-less
    direct edges — DIRECTION-RESPECTING (#7852): a direct edge is walked
    forward only where its stored ``direction`` flows forward
    (``->``/``<->`` and their legacy aliases) and backward only where it
    flows backward (``<-``/``<->`` and their aliases); ``-`` (no confidence
    transfers) is walked NEITHER way. The one historical exception is NAND:
    it keeps its always-both legacy behaviour (never back-propagating into a
    forward-only IMPL source is an IMPL rule), minus the new ``-``. The
    direct-edge traversal expands
    the frontier like the operator BFS does, so mixed subgraphs select
    operators AND direct factors together; a direct-edge-only subgraph
    yields ZERO operator ids + non-empty factor anchors (the return
    contract).

    max_hops (#395 delta A): int k = k BFS hops; None = unbounded — expand
    until the frontier is empty (the full connected subgraph from the
    anchors, direction/rel-filter constrained). For explicit k the operator
    cap (op_cap, default 200) stays a mid-BFS safety bound; for None the cap
    is lifted (genuine full closure) — internal callers only (the
    user-facing analyze door passed an explicit k while it existed; its MCP form
    was archived in #11609 batch 1 and no other door was opened — see this
    module's header).

    op_cap (#1241, epic 903-C3): truncation bound for explicit-k runs. The
    stale-first scheduler passes its per-pass operator budget through so an
    explicit budget OVERRIDES the default 200-op cap (budget > 200 lifts it;
    budget=None keeps the existing cap). Deterministic truncation — sorted
    by id — in all cases.

    DERIVED-LIVENESS (GATE-2 Q3, §5.6 item 5): an operator participates in
    EP IFF >=2 of its connected points are live (status='live') — the
    fail-closed gated-rejection (old check-5) is RETIRED; gated+
    operator-requiring bundles are ACCEPTED and the operator is EP-INERT
    until its endpoints are live. The predicate counts the operator's
    IMPL|NAND-connected points (source AND targets, undirected).

    With include_draft=False (default, #780): draft anchors, draft operators
    and draft frontier points are excluded — the shared live-only filter at
    the analyze-path call site of the four-factor-extraction set.


    ``stats`` (#6211): OPTIONAL out-parameter. When a dict is passed it is
    FILLED with what the selection actually did:

      ``truncated``      — True iff ``op_cap`` bit (the operator set this
                           returns is a strict subset of what the BFS found)
      ``operators_seen`` — operators the traversal COLLECTED before any cap
      ``operators_used`` — operators this selection RETURNS
      ``op_cap``         — the bound in force (None when lifted)

    The return value stays a 2-tuple: every existing caller is unchanged, and
    the signal is opt-in because most existing callers already own their bound
    (the Dreamer passes ``op_cap=budget`` and publishes ``budget_used``). It
    exists for the callers that do NOT own the cap — ``sdk.compute_confidence``
    — which otherwise cannot tell a full-graph ranking from a capped one: the
    stderr line is invisible to a programmatic caller, and a capped EP ranking
    is a confident number computed over a truncated topology (#6211).

    The dict is OVERWRITTEN for THIS call on every return path, never merged:
    a caller may safely reuse one dict across calls (a stale ``truncated`` must
    not leak into a later uncapped selection — #6211 review round 1).

    EPISTEMIC LABELS (#7927): an anchor, an operator's input and a direct-edge
    endpoint may each be a :Subject/:Object/:Event (§7813), so every leg below
    admits ``live.EPISTEMIC_LABELS`` — ``epistemic_label_queries`` on an
    ID-ANCHORED position (label kept, so the per-(label, property) index
    still anchors the read) and ``epistemic_disjunction`` on a TRAVERSAL
    position. Before this, a non-Point anchor selected nothing and an operator
    whose only second endpoint was non-Point looked EP-inert.
    """
    import logging
    _log = logging.getLogger(__name__)

    def _sweep(template: str, params: dict, labels: list[str]) -> list:
        """Sweep this hop's anchored legs over the labels PRESENT (#7927).

        Thin binding of ``live.epistemic_sweep`` to this projection — the
        frontier/anchor can hold a :Subject/:Object/:Event (§7813 ruling), so
        an anchored leg keeps its LABEL (the per-(label, property) index) and
        expands through ``live.epistemic_label_queries``; ``labels`` is the
        RESOLVED set for this hop, so a Point-only graph pays one query per leg
        instead of four (an unconditional sweep took the #395 AC5 40-claim
        zone from ~0.73s to ~1.50s against a 1.2s bound).
        """
        return epistemic_sweep(proj.g, template, params, labels=labels)

    collected: set[str] = set()
    factor_anchors: set[tuple[str, str, str]] = set()
    # #6211 review round 1: truncation is tracked LOCALLY, never read back out
    # of the caller-owned `stats` dict — a reused dict carrying an earlier
    # call's `truncated: True` would otherwise skip the final write below and
    # report the previous call's numbers as this one's.
    truncated = False
    frontier: set[str] = set(anchors)
    visited: set[str] = set(anchors)
    rel_types = set(rel_filter.split("|"))

    live_op = f"AND {_live_only('op.status', include_draft)}"
    live_t = f"AND {_live_only('target.status', include_draft)}"
    live_p = f"AND {_live_only('p.status', include_draft)}"
    live_b = f"AND {_live_only('b.status', include_draft)}"
    live_a = f"AND {_live_only('a.status', include_draft)}"

    # derived-liveness (GATE-2 Q3): operator participates IFF >=2 of its
    # connected points (IMPL|NAND neighbors, both directions) are live.
    # Unconditional — "live" is an absolute status (the escape hatch
    # include_draft=True widens the operator's own status filter, not the
    # endpoint-liveness rule).

    def _derived_live_operators(ids: list[str]) -> set[str]:
        """Subset of ``ids`` whose operators have >=2 live connected points.

        GATE-2 Q3 derived-liveness: an operator participates in EP iff >=2 of
        its connected points (IMPL|NAND neighbors, both directions) are live.
        "Live" matches the shared #780/#2422 ``_live_only`` semantics
        (live.py): ``status IS NULL OR status <> 'draft'`` AND NOT terminal
        (retracted/superseded/outdated/archived/deprecated status — the
        canonical ``live.TERMINAL_EXCLUDED_STATUSES`` — or the
        ``outdated=true`` flag) — an ABSENT status is LIVE (the legacy rule, and
        since #9974 R1 also the ordinary birth state of a status-less
        Object/Subject: the entity fold seeds ``status=$st``, derived-or-absent;
        the Point fold still writes ``coalesce($st, n.status, 'live')``). The
        predicate is UNCONDITIONAL
        (draft AND terminal endpoints never count toward the >=2, even under
        the include_draft escape hatch — the E2E-13.1 1-live/1-draft
        boundary pins the operator INERT; #2422 extends the same exclusion
        to terminal endpoints).
        """
        if not ids:
            return set()
        rows = proj.g.query(
            # #6211: the ANCHOR BARRIER. `MATCH (op:Point {is_operator:true})
            # -[:IMPL|NAND]-(t) WHERE op.id IN $ids` is planned as
            # `All Node Scan (t)` — the id predicate degrades to a per-record
            # filter, so this query (which runs over the WHOLE operator
            # frontier, the largest id set of the pass) paid for every node in
            # the graph. Measured on a 23,354-node / 160,000-edge fixture,
            # 200-operator frontier: 242.5 ms `All Node Scan (t)` -> 12.6 ms
            # `Node By Index Scan (op)`, identical rows. Same defect and same
            # shape as `ep._EP_ANCHOR_BARRIER` (see that constant); `WITH *`
            # rather than `WITH op` so an id predicate is never separated from
            # a variable a later clause needs (#7162).
            "MATCH (op:Point) WHERE op.id IN $ids WITH * "
            "MATCH (op)-[:IMPL|NAND]-(t) "
            "WHERE op.is_operator = true "
            # #7927: ``t`` is a TRAVERSAL position reached from the anchored
            # operator — the claim a non-Point belief feeds is epistemic too.
            f"AND {epistemic_disjunction('t')} "
            # #3139/#3154: index-independent form — a bare `= false` is
            # emptied by a GRAPH.COPY'd boolean index, making every operator
            # look inert (zero live connections) and silently starving the
            # dream selector of factors.
            "AND (t.is_operator IS NULL OR t.is_operator = false) "
            "AND t.op_type IS NULL "
            f"AND {_live_only('t.status')} "
            "WITH op, count(DISTINCT t) AS live_conn "
            "WHERE live_conn >= 2 "
            "RETURN op.id, op.label",
            params={"ids": ids},
        ).result_set
        return {
            r[0] for r in rows
            if not is_definitional_measurement_predicate(r[1])
        }

    if not include_draft and frontier:
        # #7927: id-anchored draft-anchor probe — sweep the labels PRESENT in
        # the anchor set, or a draft :Subject/:Object/:Event anchor is invisible
        # here and the live-only filter silently keeps it.
        rows = _sweep(
            "MATCH (n:{label}) WHERE n.id IN $ids AND n.status = 'draft' "
            "RETURN n.id",
            {"ids": list(frontier)},
            epistemic_labels_of(proj.g, list(frontier)),
        )
        draft_anchors = {r[0] for r in rows}
        if draft_anchors:
            frontier -= draft_anchors
            visited -= draft_anchors

    hop = 0
    while frontier and (max_hops is None or hop < max_hops):
        if not frontier:
            break
        new_ops: set[str] = set()
        new_points: set[str] = set()
        frontier_list = list(frontier)
        # #7927: resolve this hop's labels ONCE (one query on a Point-only
        # frontier) and reuse them for every id-anchored leg below.
        frontier_labels = epistemic_labels_of(proj.g, frontier_list)

        for rel in rel_types:
            if rel not in ("IMPL", "NAND"):
                continue
            safe_rel = rel.replace("'", "")

            # NAND is always bidirectional; IMPL respects direction flag
            if rel == "NAND":  # noqa: SIM114
                dirs = ("incoming", "outgoing")
            elif direction == "both":
                dirs = ("incoming", "outgoing")
            else:
                dirs = (direction,)

            # ── operator-mediated edges (existing BFS + derived-liveness) ──
            for d in dirs:
                if d == "incoming":
                    # frontier POINTS → operators pointing AT them; only
                    # operators with >=2 live connected points participate
                    # #7927: ``p`` is ID-ANCHORED (`p.id IN $frontier`) —
                    # label-swept so a :Subject/:Object/:Event anchor finds
                    # the operators pointing at it.
                    # #6211: the anchor barrier — `p.id IN $frontier` is on
                    # the pattern's FAR endpoint, so without `WITH *` the plan
                    # is a label scan of every operator and a per-record filter
                    # (same defect as `ep._EP_ANCHOR_BARRIER`, measured there).
                    rows = _sweep(
                        ("MATCH (p:{label}) WHERE p.id IN $frontier WITH * "
                         "MATCH (op:Point)-[:{rel}]->(p) "
                         f"WHERE op.is_operator = true {live_op} "
                         "RETURN DISTINCT op.id, op.label").replace("{rel}", rel),
                        {"frontier": frontier_list},
                        frontier_labels,
                    )
                    candidate_ops = [
                        r[0] for r in rows
                        if not is_definitional_measurement_predicate(r[1])
                    ]
                    for op_id in _derived_live_operators(candidate_ops):
                        new_ops.add(op_id)
                        new_points.add(op_id)
                else:  # outgoing
                    # frontier OPERATORS → their target points (expansion);
                    # only derived-live operators expand (an inert operator
                    # must not reach its targets)
                    alive = _derived_live_operators(frontier_list)
                    if alive:
                        # #7927: ``target`` is a TRAVERSAL position reached
                        # from the anchored operator — and, unlike the three
                        # legs above, this one needs no #6211 barrier: measured
                        # ``Node By Index Scan (op:Point)`` on the 160k-edge
                        # fixture (one record for a one-id frontier), so the
                        # planner already anchors it on ``op.id``.
                        rows = proj.g.query(
                            "MATCH (op:Point {is_operator:true})-[:" + safe_rel + "]->(target) "
                            f"WHERE op.id IN $ops {live_op} {live_t} "
                            f"AND {epistemic_disjunction('target')} "
                            # A keyless legacy ``:Event`` (``session_indexer`` mints
                            # ``(e:Event {eventId:…})`` with no ``id``) has NO
                            # addressable identity for an id-keyed frontier, so its
                            # widened return would be a ``None`` id in ``new_points``
                            # and in ``compute_confidence``'s seeds. Requiring ``.id``
                            # keeps the population at exactly what the PRE-widening
                            # label predicate admitted — ``coalesce(id, eventId)`` here
                            # would hand back a value that is not an ``id``
                            # (``navigation._node_identity``, #8538; #7927 review).
                            "AND target.id IS NOT NULL "
                            "RETURN DISTINCT target.id, op.label",
                            params={"ops": list(alive)},
                        ).result_set
                        for target_id, _op_label in rows:
                            if is_definitional_measurement_predicate(_op_label):
                                continue
                            new_points.add(target_id)

            # ── operator-LESS direct edges (A9, §5.6) — DIRECTION-RESPECTING ──
            # The `direction` parameter governs the direct-edge traversal too:
            # forward (frontier → neighbor) only for "outgoing"/"both";
            # backward (neighbor → frontier) only for "incoming"/"both" —
            # mirroring the operator-mediated dirs. NAND is ALWAYS both
            # (matching the operator BFS's NAND bidirectionality).
            # forward: (frontier) -[rel]-> (plain neighbor); every rel type
            # traverses forward from the frontier point. #7852: only where the
            # edge's direction actually flows forward (`->`/`<->` and their
            # legacy aliases) — a backward-only `<-` edge is never walked the
            # wrong way.
            if rel == "NAND" or direction in ("outgoing", "both"):
                # #7927: ``a`` is ID-ANCHORED (`a.id IN $frontier`) → label
                # sweep; ``b`` is the TRAVERSAL position → WHERE disjunction.
                fwd_tpl = (
                    "MATCH (a:{label})-[r:" + safe_rel + "]->(b) "
                    f"WHERE a.id IN $frontier {live_a} {live_b} "
                    f"AND {epistemic_disjunction('b')} "
                    # A keyless legacy ``:Event`` (``session_indexer`` mints
                    # ``(e:Event {eventId:…})`` with no ``id``) has NO
                    # addressable identity for an id-keyed frontier, so its
                    # widened return would be a ``None`` id in ``new_points``
                    # and in ``compute_confidence``'s seeds. Requiring ``.id``
                    # keeps the population at exactly what the PRE-widening
                    # label predicate admitted — ``coalesce(id, eventId)`` here
                    # would hand back a value that is not an ``id``
                    # (``navigation._node_identity``, #8538; #7927 review).
                    "AND b.id IS NOT NULL "
                    # #3139/#3154: index-independent non-operator predicate.
                    "AND (a.is_operator IS NULL OR a.is_operator = false) "
                    "AND a.op_type IS NULL "
                    "AND (b.is_operator IS NULL OR b.is_operator = false) "
                    "AND b.op_type IS NULL "
                    "AND (type(r) = 'NAND' "
                    "     AND coalesce(r.direction, 'bidirectional') <> '-' "
                    "     OR coalesce(r.direction, 'bidirectional') IN "
                    "        ['bidirectional', '<->', '->', 'unidirectional']) "
                    "RETURN DISTINCT b.id, a.id, type(r), r.label"
                )
                rows = _sweep(fwd_tpl, {"frontier": frontier_list}, frontier_labels)
                for (bid, aid, rtype, _pred) in rows:
                    if is_definitional_measurement_predicate(_pred):
                        continue
                    if bid not in visited:
                        new_points.add(bid)
                    factor_anchors.add((aid, bid, rtype))
            # backward: (plain neighbor) -[rel]-> (frontier); NAND always;
            # IMPL only where the edge flows BACKWARD (`<-`/`<->` and their
            # legacy aliases — never back-propagate into a forward-only edge).
            if rel == "NAND" or direction in ("incoming", "both"):
                # #7927: ``b`` is ID-ANCHORED (`b.id IN $frontier`) → label
                # sweep; ``a`` is the TRAVERSAL position → WHERE disjunction.
                # #6211: the anchor barrier (see ep._EP_ANCHOR_BARRIER) —
                # `b.id IN $frontier` sits on the far endpoint of the pattern,
                # so the unbarriered form planned as `All Node Scan (a)`.
                bwd_tpl = (
                    "MATCH (b:{label}) WHERE b.id IN $frontier WITH * "
                    "MATCH (a)-[r:" + safe_rel + "]->(b) "
                    # `1 = 1` keeps the AND-chained fragments (each begins
                    # with AND) syntactically valid after the bare WHERE.
                    f"WHERE 1 = 1 {live_a} {live_b} "
                    f"AND {epistemic_disjunction('a')} "
                    # A keyless legacy ``:Event`` (``session_indexer`` mints
                    # ``(e:Event {eventId:…})`` with no ``id``) has NO
                    # addressable identity for an id-keyed frontier, so its
                    # widened return would be a ``None`` id in ``new_points``
                    # and in ``compute_confidence``'s seeds. Requiring ``.id``
                    # keeps the population at exactly what the PRE-widening
                    # label predicate admitted — ``coalesce(id, eventId)`` here
                    # would hand back a value that is not an ``id``
                    # (``navigation._node_identity``, #8538; #7927 review).
                    "AND a.id IS NOT NULL "
                    # #3139/#3154: index-independent non-operator predicate.
                    "AND (a.is_operator IS NULL OR a.is_operator = false) "
                    "AND a.op_type IS NULL "
                    "AND (b.is_operator IS NULL OR b.is_operator = false) "
                    "AND b.op_type IS NULL "
                    "AND (type(r) = 'NAND' "
                    "     AND coalesce(r.direction, 'bidirectional') <> '-' "
                    "     OR coalesce(r.direction, 'bidirectional') IN "
                    "        ['bidirectional', '<->', '<-']) "
                    "RETURN DISTINCT a.id, b.id, type(r), r.label"
                )
                rows = _sweep(bwd_tpl, {"frontier": frontier_list}, frontier_labels)
                for (aid, bid, rtype, _pred) in rows:
                    if is_definitional_measurement_predicate(_pred):
                        continue
                    if aid not in visited:
                        new_points.add(aid)
                    # the anchor is the edge's CANONICAL (src, tgt) — the same
                    # (a.id, b.id, type) tuple the forward query records, so a
                    # bidirectional walk dedups to ONE anchor per edge (§5.6)
                    factor_anchors.add((aid, bid, rtype))

        collected |= new_ops

        # #395 (delta A): the op_cap is a safety bound for EXPLICIT k only —
        # max_hops=None means genuine full connected subgraph, so the cap is
        # lifted in the unbounded regime (degeneration guarding for the
        # interactive path lives in ep._affected_claims; this selector feeds
        # dream/anchors, both explicit-k by default). #1241: the scheduler
        # passes its per-pass operator budget as op_cap (explicit budget
        # overrides the 200 default; budget=None keeps the cap).
        if (max_hops is not None and op_cap is not None
                and len(collected) > op_cap):
            _log.warning(
                "BFS selector: collected %d operators, truncating to %d.",
                len(collected), op_cap,
            )
            if stats is not None:
                # #6211: the machine-readable half of the warning above. The
                # log line stays (an operator reading stderr still sees it);
                # the dict is what a programmatic caller can act on.
                truncated = True
                stats["truncated"] = True
                stats["operators_seen"] = len(collected)
                stats["operators_used"] = op_cap
                stats["op_cap"] = op_cap
            # Deterministic truncation — set iteration order is non-deterministic
            # (hash randomization); sort by ID for reproducible selection.
            # #9275: `key=str` — `collected` holds operator ids the engine
            # returned, and `_bfs_select_operators`' callers include graphs the
            # SDK did not write (a numeric id is addressable and runnable), so a
            # bare sort is the same mixed-type ordering crash the affected-claim
            # path no longer has.
            collected = set(sorted(collected, key=str)[:op_cap])
            break

        # Expand to new frontier points from collected operators
        if new_ops and (max_hops is None or hop < max_hops - 1):
            ops_list = list(new_ops)
            # #6211: barrier — `op.id IN $ops` must be read off the id index
            # before the expansion; unbarriered the planner walked `p` instead
            # (`All Node Scan (p)`, measured on the 160k-edge fixture).
            rows = proj.g.query(
                "MATCH (op:Point) WHERE op.id IN $ops WITH * "
                "MATCH (op)-[r:IMPL|NAND]->(p) "
                f"WHERE op.is_operator = true {live_p} "
                # #7927: ``p`` is reached from the anchored operator.
                f"AND {epistemic_disjunction('p')} "
                # The EXPANSION frontier is re-anchored by ``p.id`` on the next
                # hop, so a node with no ``id`` cannot continue it: requiring
                # it keeps the identity-less legacy ``:Event`` population at
                # exactly what the pre-widening label predicate admitted
                # (``coalesce`` would re-anchor on a value that is not an ``id``
                # — #8538; #7927 review).
                "AND p.id IS NOT NULL "
                "RETURN DISTINCT p.id, op.label",
                params={"ops": ops_list},
            ).result_set
            for p_id, _op_label in rows:
                if is_definitional_measurement_predicate(_op_label):
                    continue
                if p_id not in visited:
                    new_points.add(p_id)

        frontier = new_points - visited
        visited |= new_points
        hop += 1

    if stats is not None and not truncated:
        # Un-capped (or cap never reached): seen == used. Written on the normal
        # return too, so a caller always gets both numbers instead of having to
        # treat an absent key as "no cap" (#6211). OVERWRITES any values a
        # reused dict carried in, so the report always describes THIS call.
        stats["truncated"] = False
        stats["operators_seen"] = len(collected)
        stats["operators_used"] = len(collected)
        stats["op_cap"] = op_cap if max_hops is not None else None

    return collected, factor_anchors


# ═══════════════════════════════════════════════════════════════════
# Epic 903 (dreaming): staleness-ranked claim selection (shared helper)
# ═══════════════════════════════════════════════════════════════════


def _stale_first_claims(proj, limit: int | None = None) -> list[str]:
    """Staleness-ranked live non-operator claim ids (epic 903-C3, #1241).

    Ranks non-operator, non-draft Points by ``lastDreamedAt ASC`` with
    NULL = STALEST (FIRST) — legacy / first-deploy / crash-mid-pass claims
    (never dreamed) drain across scheduler passes. Deterministic tie-break
    by id. The scheduler's window = top-N of this ranking ∪ retained dirty
    roots; a future staleness report (I2, deferred at human gate 2) is a
    pure function of this same ranked list.

    Null semantics (D2-3): the ORDER BY keys on ``coalesce(n.lastDreamedAt,
    '')`` so nulls rank first REGARDLESS of the backend's native null
    ordering (FalkorDB sorts NULL last in ASC — a raw ``ORDER BY
    n.lastDreamedAt`` would rank never-dreamed claims FRESHEST, the
    opposite of the contract). This is the plan's explicit-null-scan-union
    alternative: one deterministic query instead of a union scan, at the
    cost of not sorting on the raw indexed property (the plain :Point(
    lastDreamedAt) index still accelerates the property access; #3154
    retired the :Point(is_operator, lastDreamedAt) composite — no engine
    indexes the boolean property).
    """
    base = (
        "MATCH (n:Point) "
        "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
        f"AND {_live_only('n.status')} "
        "WITH n, coalesce(n.lastDreamedAt, '') AS _freshness "
        "ORDER BY _freshness ASC, n.id ASC "
        "RETURN n.id"
    )
    rows = proj.g.query(
        base if limit is None else base + " LIMIT $limit",
        params={} if limit is None else {"limit": limit},
    ).result_set
    return [r[0] for r in rows]


def _stale_first_count_stamped(proj) -> int:
    """Count live non-operator claims that HAVE a ``lastDreamedAt`` stamp.

    The scheduler's all-null decision (plan W2): a graph where NOTHING has
    ever been dreamed (first deploy / legacy / crash mid-pass) degenerates
    to a single full pass — window = whole graph — regardless of budget.
    """
    rows = proj.g.query(
        "MATCH (n:Point) "
        "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
        f"AND {_live_only('n.status')} "
        "AND n.lastDreamedAt IS NOT NULL "
        "RETURN count(n)"
    ).result_set
    return int(rows[0][0])


def analyze(question: str, proj=None, *,
            entity_subgraph_ids: set[str] | None = None,
            anchor_ids: list[str] | None = None,
            max_hops: int = 1,
            rel_filter: str = "IMPL|NAND",
            direction: str = "both",
            use_llm: bool = True) -> dict[str, Any]:
    """Answer a natural language question about the Tortoise graph.

    Args:
        question: Natural language question
        proj: FalkorProjection instance (optional — for Cypher execution)
        entity_subgraph_ids: Pre-filter results to these Point IDs (entity-scoped analysis)
        anchor_ids: list of Point IDs for BFS subgraph selection (new; alternative to entity_subgraph_ids)
        anchor_ids: list of Point IDs for BFS subgraph selection (new; alternative to entity_subgraph_ids)
        max_hops: BFS expansion depth when using anchor_ids (default 1)
        rel_filter: edge types for BFS — "IMPL", "NAND", or "IMPL|NAND" (default)
        direction: IMPL edge traversal direction — "incoming", "outgoing", or "both" (default)
        use_llm: Fall back to LLM if keyword match fails

    Returns:
        {"answer": "...", "raw": [...], "pattern": "...", "query": "..."}
    """
    # BFS subgraph selection from anchor IDs
    if anchor_ids is not None and proj is not None and entity_subgraph_ids is None:
        _ops, _anchors = _bfs_select_operators(
            proj, anchor_ids, max_hops=max_hops,
            rel_filter=rel_filter, direction=direction,
        )
        # A9 (epic #902): the subgraph carries the direct-edge factor-anchor
        # endpoints too (a direct-edge-only subgraph yields zero operators
        # but a non-empty direct-factor selection, §5.6 return contract).
        entity_subgraph_ids = _ops | {p for (s, t, _t) in _anchors for p in (s, t)}
    # 1. Classify intent
    result = classify(question)
    if result is None and use_llm:
        result = llm_classify(question)
    if result is None:
        return {"answer": "I couldn't understand that question. Try asking about: "
                          "disagreement, strongest claims, counter-arguments, consensus, "
                          "uncertainty, evidence chains, trends, or grounding.",
                "raw": [], "pattern": None, "query": None}

    pattern_name, params = result
    tmpl = TEMPLATES.get(pattern_name)
    if tmpl is None:
        # #329: pattern_name comes from the LLM (untrusted) — never echo it raw
        return {"answer": "Unknown pattern requested.", "raw": [], "pattern": None, "query": None}

    # 2. Execute Cypher
    cypher = tmpl["cypher"]
    if entity_subgraph_ids is not None:
        cypher = _inject_subgraph_filter(cypher, tmpl.get("subgraph_vars", []),
                                          entity_subgraph_ids)

    rows = []
    if proj is not None:
        try:
            rows = proj.g.query(cypher, params=params).result_set
        except Exception as e:
            # #329: redact — tenants must not see raw DB errors or query text
            from .security import redact_error
            return {"answer": f"Query error: {redact_error(e)}", "raw": [], "pattern": pattern_name, "query": None}

    # 3. Format (wrapped — a malformed value must degrade, never crash the
    # whole analyze surface; security: redacted, no raw internals)
    formatter = tmpl.get("format")
    try:
        if formatter:  # noqa: SIM108
            answer = formatter(rows)
        else:
            answer = f"Found {len(rows)} results."
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception(
            "analyze formatter failed for pattern %s", pattern_name)
        from .security import redact_error
        answer = f"Formatting error: {redact_error(e)}"

    return {
        "answer": answer,
        "raw": [[str(v) for v in row] for row in rows[:20]],
        "pattern": pattern_name,
        "query": cypher,
    }


# ═══════════════════════════════════════════════════════════════════
# Gate B Tooling (epic-264 #779) — mean grounding + drift snapshot
# ═══════════════════════════════════════════════════════════════════

# Mean-absolute drift ceiling. MUST stay 0.02 — EpSafeCommit's
# max_grounding_drift (#785 seam) consumes this contract; tests pin the value.
MAX_GROUNDING_DRIFT = 0.02
# Max single-point absolute delta ceiling (R12: mean-absolute can mask
# per-point flips — the ≤5% max single-point target from the #779 issue).
MAX_POINT_DRIFT = 0.05


def _resolve_proj(proj):
    """Resolve a projection when None (lazy import — sdk/analyze are
    mutually imported at call sites, never at module load)."""
    if proj is not None:
        return proj
    from tortoise.sdk import TortoiseSDK
    return TortoiseSDK()._get_proj()


def mean_grounding(proj=None) -> float:
    """Mean over ``confidence`` of live non-operator Points (DE2E-4, #779).

    Gate B snapshot metric: sample = full live Point set, mean of the
    ``confidence`` property. Live semantics follow the #780 shared
    ``_live_only`` filter — an ABSENT status is LIVE (the legacy rule, and
    since #9974 R1 also the ordinary birth state of a status-less Object/
    Subject: the entity fold seeds ``status=$st``, derived-or-absent; the Point
    fold still writes ``coalesce($st, n.status, 'live')``), ``status: draft``
    Points are excluded. Operator Points (``is_operator: true``) are
    excluded. An empty live set returns 0.0.

    Missing-confidence extension (DELIBERATE, beyond the pinned DE2E-4
    formula): a live Point with no ``confidence`` contributes 0.5 to the
    mean (``coalesce(p.confidence, 0.5)`` — repo-wide NULL-confidence
    convention). The DE2E-4 plan formula assumes every Point carries a
    confidence; this implementation deliberately extends it so a
    confidence-less Point degrades the mean toward neutral 0.5 instead of
    erroring or being silently dropped (which would skew the mean upward).
    Asserted in ``test_mean_grounding_null_confidence_imputed_zero_five``.

    Consumed by #785's EpSafeCommit seam (resolves
    ``tortoise.analyze.mean_grounding``) for the pre/post batch check.
    """
    proj = _resolve_proj(proj)
    rows = proj.g.query(
        "MATCH (p:Point) "
        f"WHERE p.is_operator = false AND {_live_only('p.status')} "
        "RETURN coalesce(p.confidence, 0.5)"
    ).result_set
    if not rows:
        return 0.0
    # #11702 cycle 16: the imputation above is DELIBERATE and unchanged; the
    # COERCION is what must not raise. `float(r[0])` on a stored
    # `update_point(confidence="abc")` raised ValueError out of the whole
    # snapshot and the blanket `except` in `analyze()` reported the answer as a
    # formatting error (measured). A non-numeric mirror takes the same 0.5 the
    # NULL one takes.
    # #11702 cycle 24: BANDED (`belief_mirror`), like every other mirror read.
    # The 0.5 imputation below is the documented DE2E-4 extension; a stored
    # out-of-band value (`2.5`, or a legacy `"0x1p4"` that only Cypher can read)
    # is not a belief and must not enter the metric as one.
    values = [belief_mirror(r[0]) for r in rows]
    return sum(v if v is not None else 0.5 for v in values) / len(values)


def grounding_snapshot(proj=None) -> dict:
    """Pre/post batch grounding sample (Gate B tooling).

    Returns per-point confidences so BOTH ceilings can be checked: the
    ≤2% mean-absolute ceiling (``MAX_GROUNDING_DRIFT``) and the ≤5% max
    single-point absolute delta (``MAX_POINT_DRIFT``, R12).

    Returns:
        {"count": int, "mean": float, "points": {id: confidence},
         "sampled_at": ISO-8601 UTC}
    """
    proj = _resolve_proj(proj)
    rows = proj.g.query(
        "MATCH (p:Point) "
        f"WHERE p.is_operator = false AND {_live_only('p.status')} "
        # #11702 cycle 27: NO `coalesce(p.confidence, 0.5)`. The 0.5 default is
        # applied BELOW, where it belongs — it is the documented DE2E-4 drift
        # sample, not a served belief — but doing it in Cypher made an absent
        # mirror and a stored `0.5` indistinguishable at the store read, before
        # `belief_mirror` could apply the band. Reading the column raw also stops
        # the idiom this whole issue exists to delete from appearing here.
        "RETURN p.id, p.confidence"
    ).result_set
    # #11702 cycle 16: total coercion — see `mean_grounding`. The 0.5 default
    # is the documented DE2E-4 extension (a confidence-less Point degrades the
    # mean rather than being dropped), not the #11702 fabricated belief: this is
    # a drift SAMPLE over a batch, not a claim's served confidence.
    _mirrors = {r[0]: belief_mirror(r[1]) for r in rows}      # ONE coercion
    points = {k: (0.5 if v is None else v) for k, v in _mirrors.items()}
    mean = sum(points.values()) / len(points) if points else 0.0
    from datetime import datetime, timezone
    return {
        "count": len(points),
        "mean": mean,
        "points": points,
        "sampled_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
    }


def grounding_drift(pre: dict, post: dict, *,
                    max_mean_drift: float = MAX_GROUNDING_DRIFT,
                    max_point_drift: float = MAX_POINT_DRIFT) -> dict:
    """Compare pre/post batch grounding snapshots (Gate B drift check).

    Ceilings: ≤2% mean absolute (matches EpSafeCommit's
    ``max_grounding_drift=0.02`` — the #785 seam) and ≤5% max single-point
    absolute delta (R12 — a mean-absolute check alone can mask per-point
    flips). Both the per-point deltas AND the mean term are computed over
    the ID intersection (``common``) only: a Point created or deleted
    between snapshots is new/removed content, not a regression, and must
    not fail the check — a set-size change must not shift the mean past
    the ≤2% ceiling either. ``mean_abs_delta`` is the intersection-scoped
    delta (ignores pre/post ``mean`` fields; recomputed from ``points``).

    Returns:
        {"passed": bool, "mean_abs_delta": float,
         "max_point_abs_delta": float, "mean_ceiling": float,
         "point_ceiling": float, "pre_count": int, "post_count": int,
         "overlap": int} — plus "reason": "no_common_points" when the ID
        intersection is empty (review round 2: a total replacement must
        FAIL CLOSED, never vacuously pass).
    """
    pre_points = pre.get("points", {})
    post_points = post.get("points", {})
    # Means are recomputed over the ID intersection only — a set-size
    # change (created/deleted Points) must not shift the mean past the
    # ceiling (review P2: full-set means can drift on add/remove alone).
    common = set(pre_points) & set(post_points)
    if not common:
        # Zero shared Point ids (total replacement): both recomputed means
        # are 0.0, so the ceilings would trivially pass — a vacuous pass
        # (pre 0.90 → post 0.30 reported True before this fix). Fail closed
        # with an explicit signal instead of a silent 0.0-delta pass.
        return {
            "passed": False,
            "reason": "no_common_points",
            "overlap": 0,
            "mean_abs_delta": 0.0,
            "max_point_abs_delta": 0.0,
            "mean_ceiling": max_mean_drift,
            "point_ceiling": max_point_drift,
            "pre_count": pre.get("count", 0),
            "post_count": post.get("count", 0),
        }
    pre_mean = sum(float(pre_points[pid]) for pid in common) / len(common)
    post_mean = sum(float(post_points[pid]) for pid in common) / len(common)
    mean_abs_delta = abs(post_mean - pre_mean)
    max_point_abs_delta = max(
        (abs(float(post_points[pid]) - float(pre_points[pid])) for pid in common),
        default=0.0,
    )
    passed = (
        mean_abs_delta <= max_mean_drift
        and max_point_abs_delta <= max_point_drift
    )
    return {
        "passed": passed,
        "mean_abs_delta": mean_abs_delta,
        "max_point_abs_delta": max_point_abs_delta,
        "mean_ceiling": max_mean_drift,
        "point_ceiling": max_point_drift,
        "pre_count": pre.get("count", 0),
        "post_count": post.get("count", 0),
        "overlap": len(common),
    }
