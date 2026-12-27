"""Generic decision comparison script — file options/criteria/findings to the Tortoise graph
and rank options by EP confidence.

Two modes:
  1. --input <file.json|.yaml> — full decision definition
  2. --options/--criteria/--findings/--context --edges (JSON strings on CLI)

MITIGATION SEMANTICS (TRUTH vs RELEVANCE):
  - truth_edges: NAND directly on the target finding point (it's FALSE)
  - relevance_edges: mitigate the OPERATOR (it's TRUE but matters LESS, or
    — on the #14936 modulator — MORE)
    Uses mitigate_operator with the LEGACY numeric strength in [0.10, 0.50]
    (clamped below), which EP maps onto the `decrease` ladder's nearest step
    (s <= 0.293 slight x0.80, <= 0.441 moderate x0.625, else strong x0.50;
    never `decisive`). Single source of the semantics + ladder:
    tortoise/weights.py module docstring (#2315 as amended by #14936). This
    script's relevance edges can therefore only DAMPEN; a boost must be
    declared with charge='increase' + magnitude.
  - Never NAND an option/criterion point for bad fit — express fit on the operator.

OPTIONS ARE ENTITIES, CRITERIA AND FINDINGS ARE CLAIMS (#15147, #14910):
  - an option is any ENTITY playing that role. A candidate that does not exist
    yet is created as a `draft` Object (kind: WorkItem by default — size picks
    the kind, not the role); an option that already exists is named by `id` and
    is never re-minted. There is NO `option` kind.
  - criteria and findings are `statement` Points — they are claims, and the
    criteria attach to the OPTIONS as IMPL/NAND operators (never to the decision:
    ONTOLOGY §2, "the graph never says a decision was made because of these
    reasons"). Evidence proper is the `:Source` behind a claim, not a kind.
  - the decision is an EVENT (`eventKind: decision`) recording the menu
    (`consideredIn`) and, when the caller supplies one, the selection
    (`selectedIn` edges — zero or more; #15195 retired the `outcome` field).

Input format (JSON):
{
  "context": "my-decision",
  "options": {
    "opt:a": "Option A desc",                        # minted as a draft WorkItem
    "opt:b": {"text": "Option B", "kind": "Project"}, # size picks the kind
    "opt:c": {"id": "<existing entity id>"}           # already exists: as-is
  },
  "criteria": {"crit:1": "Criterion 1 desc"},            # -> statement Point
                                                          #    OR {"text": ..., "credibility": "high"}
  "findings": {"finding:1": "Finding 1 desc", "finding:2": "Finding 2 desc"},
  "decision": {"startedAt": "2026-12-01T09:00:00Z",
               "endedAt": "2026-12-03T17:00:00Z",
               "selected": "opt:a",                # option key/id, list, or "none"
               "status": "live"},                     # REQUIRED once endedAt is set
                                                      # (S3 door): concluded = "live",
                                                      # called off = "deprecated",
                                                      # replaced = "superseded"; omit the
                                                      # pair to leave it open.
                                                      # `outcome` is accepted as a legacy
                                                      # alias; null/"none" = zero edges.
  "edges": [
    ["crit:1", "IMPL", "opt:a"],
    ["crit:1", "NAND", "opt:b"],
    ["finding:1", "IMPL", "opt:a"],
    ["finding:2", "NAND", "opt:b"]
  ],
  "truth_edges": [
    {"source": "finding:1", "op_type": "NAND", "target": "finding:3"}
  ],
  "relevance_edges": [
    {"source": "crit:1", "op_type": "NAND", "target": "opt:b",
     "reason": "Not relevant for this option", "strength": 0.20}
  ]
}

Run:
  cd "$(dirname "$0")/.."
  TORTOISE_DB_URI=docker://:@127.0.0.1:16379/tortoise uv run python graph-scripts/decide.py --input docs/examples/my-decision.json
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"graph-scripts/decide.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python graph-scripts/decide.py`"
    )

import argparse
import json
import os


def _load_input(args) -> dict:
    """Load decision data from --input file or inline JSON arguments."""
    if args.input:
        input_path = args.input
        raw = open(input_path, encoding="utf-8").read()  # noqa: SIM115
        suffix = os.path.splitext(input_path)[1]
        if suffix in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError:
                print("Error: PyYAML is required for YAML input. Run: pip install PyYAML",
                      file=sys.stderr)
                sys.exit(1)
            loaded = yaml.safe_load(raw)
        else:
            loaded = json.loads(raw)
        if isinstance(loaded, dict):
            if getattr(args, "no_org_criteria", False):
                loaded["include_org_criteria"] = False
            if getattr(args, "graph", None):
                loaded["graph"] = args.graph
        return loaded

    # Inline mode: read from CLI arguments
    options = json.loads(args.options) if args.options else {}
    criteria = json.loads(args.criteria) if args.criteria else {}
    findings = json.loads(args.findings) if args.findings else {}
    edges = json.loads(args.edges) if args.edges else []
    truth_edges = json.loads(args.truth_edges) if args.truth_edges else []
    relevance_edges = json.loads(args.relevance_edges) if args.relevance_edges else []
    decision = json.loads(args.decision) if args.decision else None

    return {
        "context": args.context or "decide",
        "decision": decision,
        "options": options,
        "criteria": criteria,
        "findings": findings,
        "edges": edges,
        "truth_edges": truth_edges,
        "relevance_edges": relevance_edges,
        **({"include_org_criteria": False} if getattr(args, "no_org_criteria", False) else {}),
        **({"graph": args.graph} if getattr(args, "graph", None) else {}),
    }


# ─────────────────────────────────────────────────────────────────────────────
# #6671 / #9631 — IDEMPOTENT OPERATOR WIRING, ONE IMPLEMENTATION
#
# The lookup lives in `tortoise/decide_wiring.py` and BOTH entry points call it:
# this script and `tortoise decide` (`tortoise/__main__.py::_cmd_decide`). The
# CLI kept the per-run-only cache after #6671 fixed it here, so re-running a
# decision through `tortoise decide` still duplicated every operator (#9631,
# measured: 3 → 6 operators, 1 → 2 mitigations, opt:a 0.6592 → 0.6756). A third
# hand-maintained copy is how that happened — there is now one writer.
# ─────────────────────────────────────────────────────────────────────────────
# The repo root is importable whether this file is run as a script or loaded
# from the test suite (`--db`, `main()`'s own insert, comes too late for a
# module-level import).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tortoise.decide_wiring import (  # noqa: E402
    create_decision_nodes,
    damped_factor_ids,
    discover_goal_criteria,
    participation_roles,
    resolve_or_create_operator,
    select_damp_targets,
    select_decision_option,
    wire_goal_criteria,
)


def _lookup_decision_event(sdk, ctx: str) -> str | None:
    """Find the existing decision Event for ``ctx`` (by name), or ``None``."""
    try:
        events = sdk._get_events(eventKind="decision", limit=200) or []
        for ev in events:
            if ev.get("name") == ctx:
                return ev["id"]
        if len(events) >= 200:
            # ⛔ THE BOUNDED LOOKUP, SAID OUT LOUD (#15147 review P3-6a).
            # `_get_events` is `ORDER BY e.startedAt DESC LIMIT $lim`, so this
            # identity check only sees the 200 most recent decision events. Past
            # that the lookup MISSES and a second record is minted for the same
            # context — the exact outcome this function exists to prevent — and
            # silence is what makes it undiagnosable. A default run writes no
            # `startedAt`, which a graph with many dated decisions can push out
            # of the window entirely. Not raised to a hard failure: a new record
            # is still better than no record.
            print(f"  ⚠ the decision-identity lookup was TRUNCATED at 200 events "
                  f"and did not find {ctx!r} — if it already exists this run "
                  "files a SECOND record for the same context (a by-name read "
                  "is not available at this head)")
    except Exception as e:  # a read failure must not lose the write
        print(f"  ⚠ decision lookup failed ({e}) — writing a new record")
    return None


def _decision_event(sdk, ctx: str, props: dict, *, existing_id=None) -> tuple[str, bool]:
    """The decision Event for ``ctx`` — ONE per context, reused on a re-run.

    Returns ``(id, created)``. ``created`` is False on the reuse path; the
    caller then reads the EXISTING record's selection from its ``selectedIn``
    edges (``participation_roles``) — never from a stored ``outcome`` property,
    which #15195 retired. ⛔ The caller must report the STORED selection:
    reporting the requested one on a reused record is a false report about the
    record on the script's most-invested idempotence path (#15147 post-merge
    review P2-1).

    Events are not content-addressed (a ULID per write), so a blind
    ``_create_event`` would append a second decision record on every re-run —
    breaking the idempotence the rest of this script guarantees (#6671) and, worse,
    making "what did we decide" return N near-identical answers. The context label
    is the identity: it is the caller's own name for the deliberation.

    ⚠️ A re-run does NOT rewrite the existing record: this writer reuses the
    decision Event it finds and leaves its props and selection edges alone, so
    the same filing stays idempotent (#6671). A second run with a different
    ``selected`` therefore keeps the stored selection; name the new deliberation
    differently if it is a new decision.
    """
    if existing_id is not None:
        return existing_id, False
    return sdk._create_event(ctx, "decision", **props)["id"], True


def file_decision(sdk, data: dict, *, context_free: bool = False) -> dict:
    """File a decision definition to the graph and rank its options by EP.

    Idempotent in its WRITES (#6671): filing the same decision twice reuses the
    existing points (content-hash dedup) and the existing operators, so the
    ranking no longer depends on how many times the script was run.

    Returns a dict with ``operators`` (one row per edge, with ``reused``),
    ``confidences`` (option id → EP mean), ``iterations`` and ``converged``.
    """
    ctx = data.get("context", "decide")
    options = data.get("options", {})
    criteria = dict(data.get("criteria") or {})
    findings = data.get("findings", {})
    edges = data.get("edges", [])
    truth_edges = data.get("truth_edges", [])
    relevance_edges = data.get("relevance_edges", [])
    proj = sdk._get_proj()

    # #16784 — Graph-First Criteria Discovery runs before fresh criteria are
    # invented. Read-only; cleanly abstains when no active Goal Cascade matches,
    # and honours the explicit soft opt-out for hypothetical scenarios.
    include_org_criteria = data.get("include_org_criteria", True) is not False
    discovery = discover_goal_criteria(
        sdk,
        str(data.get("title") or ctx or ""),
        context=str(data.get("decision_context") or ctx or ""),
        include_org_criteria=include_org_criteria,
        graph=data.get("graph"),
    )
    discovered_goal_ids = [
        str(c.get("id")) for c in discovery.get("candidates") or []
        if isinstance(c, dict) and c.get("id")
    ]
    if discovery.get("opted_out"):
        print(f"  ⚖ org criteria: {discovery.get('disclosure')}")
    elif discovery.get("candidates"):
        existing_criterion_ids = {
            str(spec.get("id"))
            for spec in criteria.values()
            if isinstance(spec, dict) and spec.get("id")
        }
        for cand in discovery["candidates"]:
            gid = str(cand["id"])
            print(f"  ✓ org criterion {gid} ({cand.get('title') or gid}) — "
                  f"{cand.get('rationale') or 'matched active Goal Cascade'}")
            if gid not in existing_criterion_ids:
                key = f"goal:{gid}"
                while key in criteria:
                    key += "_"
                criteria[key] = {"id": gid}
                existing_criterion_ids.add(gid)
    elif discovery.get("abstained"):
        print("  • org criteria: no active Goal Cascade matched (abstained)")

    def _entity_exists(eid: str) -> bool:
        try:
            if sdk._get_entity(eid):
                return True
        except Exception:
            pass
        lookup = getattr(sdk, "_lookup_nodes_in_record", None)
        if callable(lookup):
            try:
                return bool(lookup(
                    [eid], labels=("Point", "Subject", "Object", "Event")))
            except Exception:
                return False
        return False

    declared_option_id_by_key = {
        key: str(spec["id"]) for key, spec in (options or {}).items()
        if isinstance(spec, dict) and spec.get("id")}
    for key, oid in declared_option_id_by_key.items():
        if not _entity_exists(oid):
            raise ValueError(
                f"decision {ctx!r}: option {key!r} names {oid!r}, which does "
                "not exist")
    claim_keys = set((criteria or {}).keys()) | set((findings or {}).keys())
    declared_claim_ids = {
        str(spec["id"])
        for spec in {**(criteria or {}), **(findings or {})}.values()
        if isinstance(spec, dict) and spec.get("id")}
    allowed_selection_tokens = (
        set((options or {}).keys()) | set(declared_option_id_by_key.values()))

    def _selection_tokens(raw) -> list[str]:
        """Parse and validate `selected`/legacy `outcome` BEFORE any write."""
        if raw is None:
            return []
        if isinstance(raw, str):
            items = [raw]
        elif isinstance(raw, (list, tuple)):
            items = list(raw)
        else:
            raise ValueError(
                f"decision {ctx!r}: `selected` must be an option key/id or a "
                f"list of them (or 'none'), got {raw!r}")
        tokens: list[str] = []
        for item in items:
            if item is None:
                continue
            token = str(item)
            if token.strip().lower() == "none":
                continue
            if token in claim_keys or token in declared_claim_ids:
                raise ValueError(
                    f"decision {ctx!r}: `selected` names {token!r}, which is a "
                    "criterion/finding, not an option")
            if token not in allowed_selection_tokens:
                raise ValueError(
                    f"decision {ctx!r}: `selected` names {token!r}, which is "
                    "not an option of this decision")
            if token in (options or {}) and token not in declared_option_id_by_key:
                _spec = options[token]
                _text = (str(_spec.get("text") or _spec.get("name") or "")
                         if isinstance(_spec, dict) else str(_spec))
                if not _text:
                    raise ValueError(
                        f"decision {ctx!r}: `selected` option {token!r} has "
                        "no text/name to create")
            if token not in tokens:
                tokens.append(token)
        return tokens

    decision_spec = data.get("decision")
    selected_tokens = None
    extra: dict = {}
    if decision_spec is not False:
        decision_spec = decision_spec or {}
        started = decision_spec.get("startedAt") or data.get("startedAt")
        if started:
            extra["startedAt"] = started
        if "endedAt" in decision_spec:
            extra["endedAt"] = decision_spec["endedAt"]
        if "status" in decision_spec:
            extra["status"] = decision_spec["status"]
        if "selected" in decision_spec:
            selected_tokens = _selection_tokens(decision_spec.get("selected"))
        elif "outcome" in decision_spec:
            # Backward-compatible input alias: the retired field is no longer
            # stored, only mapped to `selectedIn` edges.
            selected_tokens = _selection_tokens(
                decision_spec.get("outcome"))

    def _validate_create():
        """Refusals that must happen before a NEW decision is written."""
        # The door's own predicate owns the state table and the
        # deprecated-with-selection refusal.
        from tortoise.live import refuse_event_lifecycle_state
        refuse_event_lifecycle_state(
            extra, door="graph-scripts/decide.py", event_kind="decision",
            selected_count=len(selected_tokens or ()))
        # The selectedIn door also refuses a selection on a superseded
        # decision (sdk.link_entities); mirror it before the Event exists so a
        # refused run leaves no record.
        if (selected_tokens
                and extra.get("status") in ("deprecated", "superseded")):
            raise ValueError(
                f"Refused: decision {ctx!r} is {extra['status']!r} — it was "
                "called off or replaced, so it cannot select anything. "
                "WHAT TO DO: leave it ended without a selection, or declare "
                "status 'live' for a concluded decision.")

    existing_decision_id = None
    if decision_spec is not False:
        existing_decision_id = _lookup_decision_event(sdk, ctx)
        if existing_decision_id is None:
            try:
                _validate_create()
            except Exception as e:
                if isinstance(e, ValueError):
                    print(f"  ✗ decision event {ctx}: {e}")
                    raise
                print(f"  ⚠ decision event {ctx}: {e}")
                raise

    # Track all operator IDs for --context-free mode (a factor list must not
    # carry the same operator twice — EP would count one bridge as two).
    all_operator_ids: list[str] = []
    operator_rows: list[dict] = []

    # ── Options are ENTITIES; criteria and findings are STATEMENT Points ──
    #
    # ⛔ THE SHAPE LIVES IN ONE PLACE (`tortoise.decide_wiring`), not here: this
    # script and `tortoise decide` (`__main__._cmd_decide`) are the two doors to
    # the same flow, and #9631 is the measured cost of a second hand-maintained
    # copy (the CLI kept a per-run edge cache for months after the script was
    # fixed). Both call `create_decision_nodes`.
    #
    # What it writes, and why it is not the old shape: an option is any ENTITY
    # playing that role — a candidate that does not exist yet is a `draft`
    # entity, an existing one is named by id; a criterion or a finding is a
    # CLAIM, so it is a `statement` Point. Nothing here mints an `option`,
    # `criterion` or `evidence` kind (`#14910`: those are roles, not kinds).
    all_points, option_ids, option_status = create_decision_nodes(
        sdk, options, criteria, findings, report=print)

    def _resolve(name: str) -> str:
        """Resolve a key or point ID to a graph point ID."""
        if name in all_points:
            return all_points[name]
        return name

    # Reuse map keyed on the RESOLVED ids (so `--edges` names and raw ids that
    # denote the same points converge on one operator).
    created_ops: dict[tuple[str, str, str, str], str] = {}

    def _elect(src_key: str, op_type: str, tgt_key: str, label: str | None,
               *, any_label: bool = False) -> tuple[str | None, bool, str | None]:
        """Resolve-or-create the bridge and record it. Never creates a twin."""
        src, tgt = _resolve(src_key), _resolve(tgt_key)
        try:
            op_id, reused, note = resolve_or_create_operator(
                sdk, proj, op_type, src, tgt, label, created_ops,
                any_label=any_label)
        except Exception as e:
            return None, False, str(e)
        if op_id not in all_operator_ids:
            all_operator_ids.append(op_id)
        operator_rows.append({
            "source": src_key, "op_type": op_type, "target": tgt_key,
            "label": label, "id": op_id, "reused": reused,
        })
        return op_id, reused, note

    def _wire(src_key: str, op_type: str, tgt_key: str, label: str | None,
              tick: str, *, any_label: bool = False) -> str | None:
        op_id, reused, note = _elect(src_key, op_type, tgt_key, label,
                                     any_label=any_label)
        if op_id is None:
            print(f"  ⚠ {src_key} --{op_type}--> {tgt_key}: {note}")
            return None
        suffix = f" (reused {op_id})" if reused else ""
        print(f"  {tick} {src_key} --{op_type}--> {tgt_key}{suffix}")
        if note:
            print(f"  ⚠ {src_key} --{op_type}--> {tgt_key}: {note}")
        return op_id

    # ── Discovered Goal Cascades attach as criteria (idempotent, #6671) ──
    if discovered_goal_ids:
        if selected_tokens:
            option_id_values = set(option_ids.values())
            auto_targets: list[str] = []
            for token in selected_tokens:
                if token in option_ids:
                    auto_targets.append(option_ids[token])
                elif token in declared_option_id_by_key:
                    auto_targets.append(declared_option_id_by_key[token])
                elif token in option_id_values:
                    auto_targets.append(token)
            if not auto_targets:
                auto_targets = list(option_ids.values())
        else:
            auto_targets = list(option_ids.values())
        def _record_goal_op(row: dict) -> None:
            op_id = row.get("operator_id")
            if op_id and op_id not in all_operator_ids:
                all_operator_ids.append(op_id)
            operator_rows.append({
                "source": row.get("goal_id"),
                "op_type": "IMPL",
                "target": row.get("option_id"),
                "label": None,
                "id": op_id,
                "reused": bool(row.get("reused")),
            })
        wire_goal_criteria(
            sdk, proj, discovered_goal_ids, auto_targets,
            direction="->", cache=created_ops, report=print,
            on_operator=_record_goal_op,
        )

    # ── Regular edges (IMPL/NAND from criteria/findings → options) ──
    for edge in edges:
        if isinstance(edge, list):
            src, op_type, tgt = edge[0], edge[1], edge[2]
            label = edge[3] if len(edge) > 3 else None
        elif isinstance(edge, dict):
            src = edge["source"]
            op_type = edge["op_type"]
            tgt = edge["target"]
            label = edge.get("label")
        else:
            print(f"  ⚠ Unknown edge format: {edge}")
            continue
        _wire(src, op_type, tgt, label, "✓")

    # ── Truth edges: NAND the target finding POINT (it's FALSE) ──
    for te in truth_edges:
        _wire(te["source"], te.get("op_type", "NAND"), te["target"],
              te.get("label"), "⚡ truth:")

    # ── Relevance edges: mitigate the OPERATOR (TRUE but matters LESS) ──
    for re in relevance_edges:
        src = re["source"]
        op_type = re.get("op_type", "NAND")
        tgt = re["target"]
        reason = re.get("reason", "Overstated relevance")
        strength = re.get("strength", 0.30)
        # Clamp to the legacy [0.10, 0.50] band (single source:
        # tortoise/weights.py module docstring; #14936 keeps this numeric
        # spelling as the `decrease` arm of the ladder).
        strength = max(0.10, min(0.50, strength))
        label = re.get("label")
        # A relevance edge is a MITIGATION, never a claim: the selection rule
        # (one writer — `tortoise.decide_wiring.select_damp_targets`) damps every
        # single-pair bridge on the triple, refuses the ones that also claim
        # other pairs, and scopes by label when the caller names one. This script
        # never mints a claim of its own here.
        pick = select_damp_targets(proj, op_type, _resolve(src), _resolve(tgt),
                                   label)
        for note in pick["notes"]:
            print(f"  ⚠ relevance {src} --{op_type}--> {tgt}: {note}")
        targets = pick["targets"]
        if not targets:
            continue
        # Record the damped bridges as this run's edges too (they are the
        # bridges the ranking reads). EVERY damped copy, via the rule both entry
        # points share — the CLI appends all of them too (#9631 review: the two
        # callers had forked this leg, so a polluted triple produced different
        # factor lists per entry point).
        for damped_id in damped_factor_ids(targets):
            if damped_id not in all_operator_ids:
                all_operator_ids.append(damped_id)
        operator_rows.append({
            "source": src, "op_type": op_type, "target": tgt,
            "label": label, "id": targets[0], "reused": True,
        })
        try:
            for target_id in targets:
                sdk._mitigate_operator(target_id, reason, strength)
            mitigation_suffix = ("" if len(targets) == 1
                                 else f" on {len(targets)} operators")
            # ONE line, the shape every other decide writer prints: the
            # mitigation detail belongs to the relevance tick, not to a second
            # line (the pre-#6671 script printed it inline, and
            # `tortoise/__main__.py::_cmd_decide` used to).
            named = ", ".join(str(t) for t in targets)
            print(f"  ⚖ relevance: {src} --{op_type}--> {tgt} "
                  f"(mitigated {strength:.2f}{mitigation_suffix}: {reason})")
            if len(targets) > 1:
                print(f"     damped: {named}")
        except Exception as e:
            print(f"  ⚠ relevance {src} --{op_type}--> {tgt}: {e}")

    # ── The decision is an EVENT: the process, its menu, and its selection ──
    #
    # A decision is a lifecycle-bearing Event (#15147 S2/S3 own the state model
    # and refuse an illegal (endedAt, word) combination at the write door). This
    # script writes the three things it can own: the EVENT, the MENU (which
    # entities this decision weighed) and the SELECTION when the caller supplies
    # one. Selection is `(option)-[:selectedIn]->(decision)` edges (#15195
    # retired the single-valued `outcome` field), written through
    # `link_entities("selectedIn", …)` AFTER the event and menu exist.
    #
    #   ✅ `status` IS written when the caller declares one, and never invented.
    #      #13100 / S7 refused a `status` on an `:Event`; #15147 S3 replaced that
    #      refusal with the state model, which REFUSES an `endedAt` with no word.
    #      No default is derived here: the door owns the rows, and guessing a
    #      word would report a state the caller did not state.
    #
    # THE MENU IS `consideredIn` (#15147 S4) — one edge per weighed option, for
    # ANY of the four epistemic labels. ⛔ It used to be a hardcoded
    # `aboutObject`, which is a MIS-TYPED edge the moment an option is not an
    # `:Object`: an existing `:Point` or `:Subject` option was linked with a
    # label-typed rel that disagrees with `STRUCTURAL_REL_LABELS`, silently.
    #
    # ⛔ NO ROLE IS WRITTEN, and none needs to be (S4's owner decision,
    # 2026-12-04). A role attribute cannot ride a structural edge (no property
    # parameter, and the journal declines properties), so the role is DERIVED
    # from the `consideredIn`/`selectedIn` edges plus `endedAt`: selected = a
    # `selectedIn` edge names it, rejected = ended and not selected, considered =
    # not ended and not selected. `decide_wiring.participation_roles` is the ONE
    # derivation; see its docstring. ⛔ Not `participatesIn` (that is
    # `Subject -> Event` / `schema:attendee`, minted by the event write path
    # from the participant list).
    decision_id = None
    created = False
    requested_selection = None
    if decision_spec is not False:
        try:
            if selected_tokens is not None:
                requested_selection = []
                option_id_values = set(option_ids.values())
                claim_ids = set(all_points.values()) - option_id_values
                for token in selected_tokens:
                    if token in option_ids:
                        resolved = option_ids[token]
                    elif token in declared_option_id_by_key:
                        resolved = declared_option_id_by_key[token]
                    elif (token in option_id_values
                          or token in declared_option_id_by_key.values()):
                        resolved = token
                    elif token in claim_ids:
                        raise ValueError(
                            f"decision {ctx!r}: `selected` names {token!r}, "
                            "which is a criterion/finding, not an option")
                    else:
                        raise ValueError(
                            f"decision {ctx!r}: `selected` option {token!r} "
                            "was not created")
                    if resolved not in requested_selection:
                        requested_selection.append(resolved)
            decision_id, created = _decision_event(
                sdk, ctx, extra, existing_id=existing_decision_id)
            if created:
                print(f"  ✓ decision event {ctx} → {decision_id}")
            else:
                stored_selection = sorted(
                    participation_roles(sdk, decision_id)["selected"])
                if (requested_selection is None
                        or set(requested_selection) == set(stored_selection)):
                    print(f"  ✓ decision event {ctx} → {decision_id} (reused"
                          + (f"; selected {stored_selection}"
                             if stored_selection else "") + ")")
                else:
                    # ⛔ THE REQUEST IS NOT THE RECORD. This run reuses the
                    # existing decision and does not rewrite its selection, so
                    # the requested selection did NOT apply and saying it did
                    # would be a false report.
                    print(f"  ⚠ decision event {ctx} → {decision_id} REUSED: "
                          "the record keeps selected "
                          f"{stored_selection!r}; this run's requested "
                          f"selection {sorted(requested_selection)!r} is NOT "
                          "applied (revise a decision by writing a NEW event)")
        except Exception as e:
            # ⛔ EVERY VALIDATION REFUSAL ON THIS PATH IS A `ValueError` — keyed
            # on the TYPE, never on message text. This `except` used to swallow
            # a refusal: the run printed a ⚠, exited 0, and filed NOTHING — a
            # false PASS on the one record this script exists to file.
            # Non-`ValueError` failures (a connection that went away) keep the
            # soft path: a lost write there is recoverable by re-running.
            if isinstance(e, ValueError):
                print(f"  ✗ decision event {ctx}: {e}")
                raise
            print(f"  ⚠ decision event {ctx}: {e}")
            decision_id = None
            created = False

    def _rollback_new_decision():
        """Undo a freshly created Event when its menu/selection writes fail."""
        if not created or not decision_id:
            return
        try:
            sdk.delete_knowledge(decision_id)
        except Exception as e:
            print(f"  ⚠ could not roll back new decision event {decision_id}: {e}")

    if decision_id:
        menu_linked = 0
        for pid, oid in option_ids.items():
            try:
                # `_create_edge` is idempotent (MERGE), so a re-run re-asserts
                # the same menu without minting twins. The SOURCE is the option
                # and the TARGET is the decision event — `(entity)-[:consideredIn]
                # ->(:Event)` — so the menu is label-agnostic by construction.
                res = sdk._create_edge("consideredIn", oid, decision_id)
                if (not isinstance(res, dict)
                        or res.get("created") is not True):
                    raise ValueError(
                        f"Refused: menu edge {ctx} → {pid} was NOT created")
                menu_linked += 1
            except ValueError as e:
                print(f"  ✗ menu {ctx} → {pid}: {e}")
                _rollback_new_decision()
                raise
            except Exception as e:
                print(f"  ⚠ menu {ctx} → {pid}: {e}")
                _rollback_new_decision()
                raise
        if option_ids:
            if menu_linked == len(option_ids):
                print(f"  ✓ menu: {menu_linked} option(s) linked to the decision")
            else:
                print(f"  ⚠ menu: {menu_linked} of {len(option_ids)} option(s) "
                      "linked to the decision")
        # Selection edges come AFTER the event and menu; only a freshly created
        # decision gets them. A reused record keeps its stored selection.
        if created and requested_selection is not None:
            if requested_selection:
                written = 0
                for sel_id in requested_selection:
                    try:
                        picked = select_decision_option(
                            sdk, decision_id, sel_id)
                        res = picked.get("selection_result")
                        if (not isinstance(res, dict)
                                or res.get("created") is not True):
                            raise ValueError(
                                f"Refused: selection {sel_id!r} was NOT written "
                                f"to decision {decision_id!r} (the selectedIn "
                                "edge was not confirmed created)")
                    except ValueError as e:
                        print(f"  ✗ selection {ctx} → {sel_id}: {e}")
                        _rollback_new_decision()
                        raise
                    except Exception as e:
                        print(f"  ⚠ selection {ctx} → {sel_id}: {e}")
                        _rollback_new_decision()
                        raise
                    written += 1
                    concluded = res.get("concluded")
                    if isinstance(concluded, dict):
                        print(f"  ✓ selection concluded the decision at "
                              f"{concluded.get('endedAt')}"
                              + (f" ({concluded.get('basis')})"
                                 if concluded.get("basis") else ""))
                    added = res.get("added_to_menu")
                    if isinstance(added, dict):
                        print("  ✓ selection also added the menu edge for "
                              f"{sel_id}")
                    close = res.get("close_readings")
                    if (isinstance(close, dict)
                            and close.get("written") is None
                            and close.get("error")):
                        print(f"  ⚠ close readings {ctx}: {close['error']}")
                print(f"  ✓ selection: {written} option(s) selected on the "
                      "decision")
            else:
                print("  ✓ selection: none (zero selectedIn edges)")
        if option_ids:
            # The roles are a READ, not a write (S4): show what the record now
            # DERIVES, so "which did we reject" is answerable from the run it
            # was asked about. Reported only when it can be read; a failure here
            # must not fail the filing that already succeeded.
            try:
                derived = participation_roles(sdk, decision_id)
                if derived["roles"]:
                    counts: dict[str, int] = {}
                    for _role in derived["roles"].values():
                        counts[_role] = counts.get(_role, 0) + 1
                    print("  ✓ roles (derived): " + ", ".join(
                        f"{n} {role}" for role, n in sorted(counts.items()))
                        + (" — selection not in the menu"
                           if derived["selected_not_in_menu"] else ""))
            except Exception as e:
                print(f"  ⚠ roles {ctx}: {e}")

    # ── Compute confidence per option ──
    result: dict = {"context": ctx, "operators": operator_rows,
                    "confidences": {}, "iterations": 0, "converged": None,
                    "criteria_discovery": discovery}

    def _option_confidences(ep: dict) -> dict[str, float]:
        # Ranking reads the OPTION ENTITIES (#15147 S5). EP propagates across
        # :Point/:Subject/:Object/:Event (#7813), so an Object option carries a
        # posterior exactly as the old option Point did — this is the same read
        # on the layer the model puts the candidate on.
        confs = ep.get("confidences") or {}
        out: dict[str, float] = {}
        for pid, cid in option_ids.items():
            mean = confs.get(cid, {}).get("mean")
            if isinstance(mean, (int, float)):
                out[pid] = float(mean)
        return out

    try:
        if context_free and all_operator_ids:
            print(f"  (context-free mode: {len(all_operator_ids)} operator factors)")
            ep = sdk._compute_confidence(factors=all_operator_ids)
        else:
            try:
                ep = sdk._compute_confidence()
            except Exception as wide_err:
                # The graph-wide pass can refuse on state that is not this
                # decision's (an uncalibrated foreign claim, a fail-closed
                # calibration posture); that must not cost us OUR ranking.
                print(f"  ⚠ graph-wide EP pass refused: {wide_err}")
                ep = {"confidences": {}, "iterations": 0, "converged": None}
        opt_conf = _option_confidences(ep)
        if not opt_conf and all_operator_ids and not context_free:
            # #6671: the writes are idempotent now, so a re-run dirties nothing
            # and the incremental no-arg pass can return a "successful" pass
            # with NO posterior for THIS decision's options — the ranking would
            # silently vanish while the run still reports success (the
            # `[ep-ran]` fail-open shape). The graph may also carry another
            # writer's dirty roots whose posteriors are not ours, so the test
            # is "did OUR options rank", never "was the result non-empty".
            print("  (no posterior for this decision's options — ranking this "
                  "decision's operator factors)")
            ep = sdk._compute_confidence(factors=all_operator_ids)
            opt_conf = _option_confidences(ep)

        if opt_conf:
            print(f"\n✓ EP computed: {ep['iterations']} iterations, "
                  f"converged={ep['converged']}")
            print("\n=== OPTION CONFIDENCE (higher = more supported) ===")
            ranked = sorted(opt_conf.items(), key=lambda kv: kv[1], reverse=True)
            name_width = max(len(pid) for pid in opt_conf)
            for pid, c in ranked:
                bar = "█" * int(c * 20) + "░" * (20 - int(c * 20))
                print(f"  {pid:<{name_width}}  {c:.4f}  {bar}")
        else:
            # A pass over zero posteriors is not a ranking, and must not be
            # reported as converged.
            print(f"\n⚠ EP produced NO posterior for this decision's options "
                  f"({ep['iterations']} iterations) — the ranking is EMPTY, "
                  "not converged")
        result.update(confidences=opt_conf, iterations=ep["iterations"],
                      converged=ep["converged"])
    except Exception as e:
        print(f"\n⚠ compute_confidence: {e}")

    # ── Why there is no ranking, when there is none ──
    #
    # Named rather than left to be guessed at, because the most likely cause is
    # a fact about the MODEL and not a bug: a candidate that does not exist yet
    # is a DRAFT entity (#15147's design note §2), and a draft is EP-INERT in the
    # committed calculation — `_live_only` strips it, and an operator with a
    # stripped endpoint is degenerate and skipped (the "1/2 inputs stripped" log
    # line). Ranking a draft pool is the read-only SCENARIO's job (#15147 S8),
    # which does not exist yet; borrowing the committed pass for it would write
    # the drafts into the posterior and leak them into every later run — the
    # design note §5, `ep.py`'s persisted messages.
    #
    # Placed HERE, after the EP block, on purpose: the factor retry above can
    # raise (an uncalibrated foreign claim, a fail-closed calibration posture)
    # and the outer handler swallows it, so a message inside the confidence
    # branch is exactly the message a reader would not get.
    if option_ids and not result.get("confidences"):
        unranked = sorted(pid for pid in option_ids
                          if pid not in (result.get("confidences") or {}))
        # ⛔ THE CAUSE IS DERIVED, NEVER ASSUMED. Draft-inertness is one way to
        # get here and a calibration refusal is another (and on a fresh graph it
        # is the COMMON one), so asserting the draft explanation unconditionally
        # would point a reader at the wrong thing — a false diagnosis is worse
        # than none. Only options whose STORED status is `draft` are named as
        # draft-inert; `unknown` is its own bucket, because a status this run
        # could not read is not evidence about the cause either way (#15147
        # review P3: an option named by id used to fall into `others` and be told
        # "this is not a draft-inertness issue" whatever its real status was).
        drafts = [pid for pid in unranked if option_status.get(pid) == "draft"]
        unknown = [pid for pid in unranked
                   if pid not in drafts
                   and option_status.get(pid) in (None, "existing")]
        others = [pid for pid in unranked
                  if pid not in drafts and pid not in unknown]
        print("\nℹ NO RANKING. Not converged, and not a ranking of zero.")
        if drafts:
            print("  • " + ", ".join(drafts) + " — a `draft` entity is EP-INERT "
                  "in the COMMITTED calculation by design (#15147 design note "
                  "§2/§5): `_live_only` strips it and the operator is skipped as "
                  'degenerate. Declare {"status": "live"} for a candidate that IS '
                  "an already-committed work item — ⚠️ that only takes effect when "
                  "the entity is CREATED: an existing draft keeps its word, "
                  "because an object write never rewrites `status` on a re-run "
                  '(#1350\'s clobber guard), so promoting one is '
                  "`update_point(id, status='live')` or a fresh entity. A pool "
                  "that does not exist yet is ranked by the read-only scenario, "
                  "which is not built yet (#15147 S8).")
        if unknown:
            print("  • " + ", ".join(unknown) + " — its STORED status could not be "
                  "read, so this run will not guess a cause: see the EP refusal "
                  "above, and check the entity's own status.")
        if others:
            print("  • " + ", ".join(others) + " — the stored status is not "
                  "`draft`, so this is NOT draft-inertness: see the EP refusal "
                  "above; the usual cause is an uncalibrated claim in the "
                  "operator's reachable set (calibrate it, or "
                  "calibrate_summary() for the full list).")

    # ── Verify structure ──
    try:
        struct = sdk._check_structure()
        ctx_issues = [i for i in struct
                      if ctx in str(i.get("id", "")) or ctx in str(i.get("message", ""))]
        print(f"\n✓ Structure check: {len(struct)} issues total, "
              f"{len(ctx_issues)} in context '{ctx}'")
        result["structure_issues"] = len(ctx_issues)
    except Exception as e:
        print(f"⚠ check_structure: {e}")
    return result


def main():
    p = argparse.ArgumentParser(
        prog="decide.py",
        description="Compare options via EP belief propagation on the Tortoise graph",
    )
    p.add_argument("--input", "-i", type=str, default=None,
                   help="Path to JSON or YAML input file with full decision definition")
    p.add_argument("--options", type=str, default=None,
                   help='JSON dict of option names to descriptions, e.g. \'{"opt:a":"desc"}\'')
    p.add_argument("--criteria", type=str, default=None,
                   help='JSON dict of criterion names to descriptions')
    p.add_argument("--findings", type=str, default=None,
                   help='JSON dict of finding names to descriptions')
    p.add_argument("--context", "-c", type=str, default=None,
                   help="Domain context for the decision (default: 'decide')")
    p.add_argument("--decision", type=str, default=None,
                   help='JSON decision-event props, e.g. '
                        '\'{"selected":"opt:a","status":"live"}\'; '
                        '"false" suppresses the decision-event write '
                        '(legacy "outcome" accepted as the selection)')
    p.add_argument("--edges", type=str, default=None,
                   help='JSON list of [source, op_type, target] tuples')
    p.add_argument("--truth-edges", type=str, default=None,
                   help='JSON list of truth challenge edges: [{source, op_type, target}]')
    p.add_argument("--relevance-edges", type=str, default=None,
                   help='JSON list of relevance mitigation edges: [{source, op_type, target, reason, strength}]')
    p.add_argument("--db", type=str, default=None,
                   help="Override TORTOISE_DB_URI (docker:// URI)")
    p.add_argument("--context-free", action="store_true",
                   help="Compute confidence via explicit operator factors instead of context isolation")
    p.add_argument("--no-org-criteria", action="store_true",
                   help="Soft opt-out (#16784): skip Graph-First discovery of active "
                        "Goal Cascades/priorities/rules/standards/strategies for a "
                        "hypothetical decision, with explicit disclosure")
    p.add_argument("--graph", type=str, default=None,
                   help="Optional graph-name override for Goal Cascade discovery")

    args = p.parse_args()

    if not args.input and not args.options:
        p.print_help()
        print("\nError: --input or --options required", file=sys.stderr)
        sys.exit(1)

    data = _load_input(args)

    ctx = data.get("context", "decide")
    if not data.get("options"):
        print("Error: at least one option required", file=sys.stderr)
        sys.exit(1)

    # Connect to graph
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tortoise.sdk import TortoiseSDK  # noqa: I001
    from tortoise.projection import FalkorProjection

    uri = args.db or os.environ.get("TORTOISE_DB_URI", "docker://:@127.0.0.1:16379/tortoise")
    # Pass the resolved URI through the env so TortoiseSDK() never constructs
    # the DEFAULT embedded store (resolve_db_path) — otherwise the constructor's
    # cross-process busy probe throws EmbeddedStoreBusyError whenever another
    # process already holds ~/.tortoise/tortoise.db (order-dependent CI flake in
    # the decide smoke test; the script only uses the URI projection below).
    if args.db:
        os.environ["TORTOISE_DB_URI"] = uri
    sdk = TortoiseSDK()
    sdk._proj = FalkorProjection.from_uri(uri)

    try:
        file_decision(sdk, data, context_free=args.context_free)
    finally:
        if sdk._proj:
            sdk._proj.close()

    print(f"\nDone. Decision comparison filed to context='{ctx}'")


if __name__ == "__main__":
    main()
